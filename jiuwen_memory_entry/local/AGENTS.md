# 本机记忆服务（local）

## 模块地图

| 文件 | 职责 |
|---|---|
| home.py | 数据目录解析（`JIUWEN_MEMORY_HOME` / `~/.jiuwen-memory`）、`MemoryHome` 路径、`init_home` 模板渲染（0600 原子写） |
| service_template.yaml | 服务配置模板：文档模式 + SQLite 固定路径 + `local_token` + 接续策略开启 |
| locks.py | 私有目录创建与只读核验、跨进程文件锁；Portal 与本机服务共用，Windows Local 导入的目录创建与 SQLite 文件核验在 POSIX 上显式拒绝 |
| discovery.py | 发现文件 `run/service.json`、无认证探活、`ensure_service` 默认只连接，显式授权后启动 |
| swarm.py、_swarm.py、_swarm_connections.py | Worker 句柄、所有权锁与启停确认、临时接入的授权撤销与按实例恢复 |
| service.py | 常驻进程：`/local/*` 路由、租约、上次监听端口复用、reload 保端口与 nonce、空闲退出、hook recall/capture/retry、后台恢复和同步任务生命周期；Portal 模型设置写入 service.yaml 旁的版本化私有覆盖库 |
| client.py | `ServiceClient`（status/health/lease/release/reload/post）；同步恢复长请求共用 `SYNC_REQUEST_TIMEOUT`，调用时传入 `post(timeout=...)`，不改变默认查询等待时间 |
| cli.py | `init`（交互终端完成后询问扫描授权）/ `portal` / `service` / `connect` / `disconnect` / `cleanup`（核验并清理 DSH 旧记录） / `hook` / `hooks` / `sync`（提交后台任务并轮询结果）/ `scan` / `takeover` / `migrate` / `space` / `op` 子命令 |
| portal_catalog.py | 从宿主注册表、扫描快照和安装记录生成客户端卡片，按实例关联接入目标 |
| portal_agents.py | 本机管理链接、浏览器操作、HTTP 定期扫描及独立安装进程 |
| portal_imports.py | 固定个人 HTTP Portal 与本机 Operator Portal 的历史记忆导入；后者把已确认来源导入项目共享空间，校验来源授权和共享引用；Windows Local 导入核验实际访问的存储 |
| swarm_video.py | Swarm 托管的默认 Local 服务按安装身份和项目绑定视频目录，加载 Portal 的视频、音频和 Embedding 配置。共享 Embedding 独立校验并保留。视频装配失败时只关闭视频运行能力，保留可用的配置修复入口 |
| swarm_model.py | 按本机服务配置锁保存宿主传入的默认模型，service.yaml 保存受保护的凭据引用；不判断宿主模型选择或初始化时机 |
| swarm_legacy_storage.py、_swarm_inventory.py、_swarm_merge.py | 核对 0.2.2 managed-http 归属，合并到标准 Local 路径，记录进度，校验后清理旧库 |
| http_agents.py | HTTP 实例的 Agent 安装记录、令牌与宿主 MCP 配置 |
| mcp_check.py | 以宿主配置的解释器和安装身份启动 stdio 桥，完成握手并检查记忆工具列表 |
| install.py | `connect`/`disconnect` 步骤 0–6：安装 ID、令牌、连接登记、空间成员、reload、状态核对、宿主配置合并 |
| hosts/ | 宿主注册表 `registry.HOSTS`：每个宿主声明 `CAPABILITIES`、MCP/Skill/hook 写入器、hook 默认值、`syncable`/`native_hooks`/`manual_ok` 与实例探测；`MCP_WRITERS`/`HOOK_WRITERS`/`HOOK_DEFAULTS`/`SYNC_HOSTS`/`HOOK_HOSTS` 均由注册表派生。安装/CLI 只消费注册表，新增宿主不需要改安装分支。当前宿主：AutoSwarm、Codex、DSH、Hermes、WorkBuddy、JiuwenSwarm（原生、不可同步、手动落地）。AutoSwarm 默认项目空间保留 20 位路径摘要，仅截短目录前缀以满足 Portal 的 128 字符限制。 |
| sync/ | 宿主记忆同步。`grant.py` 授权单、`access.py` 受限只读访问、`model.py` 稳定 `ItemId`/`ScanResult`、`ledger.py` 来源/输出/待清理三表、`engine.py` 写入与判删、`space.py` 空间锁/恢复、`plan.py` 冻结计划、`tasks.py` 持久化后台任务与受限 worker |
| trajectory.py | Hook、MCP 和历史读取器共用的工具配对、轨迹编码、标识和写入元数据。不得依赖 sync 或构造导入条目 |
| sync/readers/ | 各宿主读取器保留普通问答的文本和编号规则。sessions.py 按轮次收集历史事件，使用 trajectory.py 配对工具步骤，生成轨迹 ImportItem |
| turns.py | 每轮待写记录、任务选择、操作记录（冻结请求/回执/状态/保留期） |
| capture_filter.py | 注入记忆剔除与答案截断；召回注入标记常量与 `strip_context_blocks`（同步入账前也调用） |
| scan.py | 本机 Agent 扫描与自动接入（D16）：`ScanGrant`（`scan.json`，0600，`scan_grant_lock` 下读改写）、限定用户目录访问范围的 `PathView`、Windows 桌面产品探测 `hosts/windows_desktop.py`、`ProbeResult`、`probe_all`、`candidates`/`connect_results`、忽略与恢复、待授权同步 |
| hooks.py | 项目解析、绑定选择、recall 预算、按绑定分流任务和普通轮次、capture 冻结与回放、回显鉴权、retry |
| profile.py | Local 用户画像的身份范围及显式工作地点陈述识别 |
| hosts/swarm_hook_scene.py | 复用 Swarm 场景策略，在服务进程内调用现有数据接口 |
| recovery.py | 后台推进非终态操作（经安装令牌走服务自身 `/local/hook/retry`） |
| migrate.py | `plan_migration`/`apply_migration`/`recover_admin`（D12） |

## 行为铁律

- 常驻文档调度启用时，已验证的 Swarm 项目按空间登记每天一次的经验整理，复用内核任务和进度。手动操作必须重新核对绑定和空间权限。
- 本机经验整理默认启用技能生成，显式设置 `memory_api.globals.experience.skill: false` 可关闭。只保存技能草稿，不自动发布或安装。目录取自本机经验写入器的配置，路径不写入共享任务明细，也不接受浏览器指定。
- 本机操作者手动安装生成的技能时，按已验证的同空间接入记录解析技能目录，共用目录仅写一次。写入前在实例锁内复核连接，不覆盖现有文件。独立副本不登记为接入资源，断开接入时保留。
- 技能安装状态按实际文件与预览正文逐字节比对。查询和写入共用路径与冲突判定，查询不得创建目录或文件。

- 未启用经验时，普通 Hook 仍可写入问答，跳过轨迹构建并停止待恢复的经验写入。启用经验后，第三方普通 Hook 在原召回时限内以原请求身份并行查询安装项目的经验。普通记忆与画像共同排序取前 `top_k` 条（默认 10），经验按独立排序去重后追加，最多 `min(top_k, 5)` 条。两组共用 16 KiB 返回限制。未授权、经验查询超时或无结果不阻断普通召回。轨迹须与会话一并授权，按独立来源记账并复核已有产出。
- Local 共享导入使用 `portal-operator` 和服务默认空间，普通写入与回执不绑定个人用户。经验轨迹输入和回执使用认证主体，提炼结果按组织和空间保存。两类条目共用来源授权、去重、重抽和失败恢复流程。
- 同一宿主的历史轨迹与 Hook 使用相同的轨迹标识。共享导入核对同空间、同会话的有效 Hook 回执，跳过已产出的轨迹，不接管其输出引用。
- 核验、重抽和清理经验产物时按服务端解析的经验空间访问。只有确认全部旧产物缺失时，常规导入才为相同轨迹重新发起提取，读取异常保留原进度。
- 经验请求与普通轮次一起冻结，工具内容先清洗。普通写入确认后只保留经验请求，沿用每轮操作锁、回执查询、安装令牌和后台恢复。经验失败不得重写普通对话。授权失效、请求过期或达到重试上限时终止经验写入并清除请求。
- Codex 逐事件读取，超限时保留之前的完整轮次。WorkBuddy 对单条记录和整份会话分别限流，超限时丢弃该文件的暂存结果，标记扫描不完整。自动采集与历史导入在步骤总预算内保留完整参数和返回。超限时先缩短长字段并保留首尾，仍放不下时优先保留错误、验证和近期步骤，恢复原始顺序后再组装轨迹。
- `trajectory.py` 在裁剪结果前解析配对工具的错误标记。历史读取和 Python Hook 共用转换逻辑，Hook 与 MCP 的 `steps[].error` 和宿主明确返回的失败统一写入工具消息 `is_error`。未观察到错误不构成任务成功证据。工具名称、结果正文和调用次数各自保留原有语义。
- 轨迹读取按宿主提取前台执行结果，重复调用标识、命令冲突、后台执行或退出状态缺失时不得推断成功。Python Hook 在现有 `steps[].result` 内携带已配对命令的退出状态与有界预览，服务再次按安装宿主复核。MCP 只接收原步骤字段。
- 第三方 MCP 主动提交可附本任务检索得到的 `retrieved`。桥仅核对当前连接返回的引用，服务复核完整内容摘要后按原始工具轨迹去重。引用不计入工具步骤，也不代表有帮助或有害。
- 新建服务模板省略 `llm_max_tokens`。仅 Swarm 专属 Home 在加载时默认将全局值用于普通请求，不改写配置文件。独立服务保留全局限制，接入 Swarm 客户端不改变该行为。

- Codex 优先识别 CLI，找不到时可用 Windows 已登记的 Codex 应用包或 macOS 标识匹配的 Codex.app 及其可执行文件证明安装。仅有配置目录不足以接入。两种入口共享配置根和实例。
- Codex Hook 使用 MCP 的启动程序和当前 Local 目录，每个事件单独写入命令组。Windows 按 Codex 的默认顺序优先生成 PowerShell 命令，找不到 PowerShell 时回退到 cmd。只读替换预检跳过当前安装的命令和混合命令组，继续列出其他可替换项。合并时在文件锁内复核，拒绝整组替换混合命令或覆盖用户编辑。重连可升级同一安装的标准旧平铺命令。变更启动程序或 shell 时，只有文件路径、事件、安装 ID 和完整单命令组与安装记录匹配才原位更新，断开时按最新记录精确回滚。信任由用户在 Codex 中确认。

- Dreaming 租约竞争由内核在同一进程内执行有界重试。独立入口透传退出码，启动失败或超时指向服务日志。systemd-run 成功移交后只等待原服务就绪，确认该单元停止时提前报错，禁止重复拉起。
- `ensure_service(home)` 默认只发现存活服务。仅用户主动执行 `service start` 或 `service restart` 时传入 `allow_start=True`。初始化、接入、Portal、校验、同步和迁移不能隐式启动服务。服务不可用时接入和迁移须在写入安装或配置之前失败。
- `SwarmLocalService` 在专属 Home 启动服务，Worker 持有本次子进程句柄与锁。底层 `swarm_worker` 仅在本次新启动服务时返回 `started_by_worker=True`，借用独立服务时由原宿主管理其生命周期。
- 仅专属 Worker 可迁移同一数据根目录内的 managed-http 库。已有 Local 数据和此前原地绑定均须迁入标准 Local 路径。只按经核验的安装身份补齐成员资格，禁止推理改写正文。先核验新库对账结果、权限和源文件清单，成功后才清理旧目录。详见 F17 D12。
- 迁移清单应包含共享经验的配套元数据。原个人 HTTP 的 Portal 覆盖库与配套密钥仅私有归档，清理前复核摘要，禁止覆盖 Local 的生效配置。
- 运行中的 Worker 锁与临时启动记录共同标识该次启动。CLI 以运行锁释放确认停服完成。旧服务持锁时不得清理其发现文件或拉起替代服务。停服后新到达的请求不参与排空。后台扫描无法核实 Worker 身份时报告错误，在保存快照或自动接入前结束。
- 所有第三方 MCP、Hook 和 Provider 只发现活服务。CLI 的 `service ensure` 只查状态。本机 MCP 只复用原实例，失去原服务或 Worker 后自行退出。
- 安装令牌轮换时，用原服务的认证状态核对安装 ID、连接器、主体和项目。只有认证阶段拒绝的请求才可标为 `before_dispatch`，不得让业务执行后的 401 触发写入重放。
- Worker 关闭栈释放锁，由 Swarm 等待服务清理和进程退出；超时后只通过本 Worker 持有的原始子进程句柄强杀托管进程，不按裸 PID 查找或终止。服务只监控启动时绑定的 Worker，失锁后执行清理，重载和 Provider 关闭不触发。仅对本次新增或恢复的第三方安装先撤销令牌再按记录回滚，保留用户原有安装和修改。自动恢复必须逐实例同意并复核原授权，历史导入与自动扫描不能代替确认。
- 打包 Worker 借用独立服务时，桥接锁只影响同一可执行文件、同一服务实例的本机 MCP 桥。不得按进程名结束宿主或独立服务。
- 服务只向 Portal 提供自身的 Worker 绑定，状态轮询不探测文件锁。授权操作仍校验当前 Worker。恢复期间仅为当前上下文补全原宿主目录，不改全局环境。清理未完成时保留实例归属，所有接入路径须阻止重接。
- Worker 在服务运行锁内登记启动记录。重载等待自动恢复，不能等待主动请求重载的普通接入。排空和重新装配时复查 Worker。停服仅回收本服务持有句柄的扫描和 Portal 操作子进程。Worker 失联引起的取消不累计为宿主失败。
- Worker 启动的独立 AM 子进程跨重载持续监测 Worker，运行时关闭受阻时也能检测失联。从进入停服起共用 30 秒收尾时限。同步在条目之间中断，历史导入来源查询按各自进程句柄回收。超时记录失败后仅退出本进程，下次启动补偿。独立启动、类库调用和正常重载不能触发强制退出。
- 停服时各客户端共用剩余清理时间。实例锁、同步锁可限时等待，文件占用重试覆盖各第三方宿主的 MCP、Codex Hook 和共享 Skill。重试须重新核对原条目，不覆盖外部修改，不重复撤权。手动断开、启动补偿和正常重载不启用停服重试。
- 自动恢复换发令牌前只读检查待写入的配置层。临时占用只限次重试检查，发现替换冲突须保留配置和原撤权状态，不能代替用户确认。
- 断开时在 Skill 锁内核对摘要和清单，清除当前归属及可确认已失效的同目录安装。安装目录已删除时须有匹配的 `owner_homes` 摘要或 MCP 恢复记录。保留其他服务、归属不明和待清理的安装。最后一个归属释放后只删受管文件和本工具创建的空目录。
- Swarm 停服删除 Skill 正文前须持久化本次核验的清单摘要。正文仍在时按当前清单核对归属和内容，再次删除前更新已变化的清理摘要。仅剩清单时核对已保存的清理摘要，旧记录缺少该摘要才使用安装时的正文摘要。当前 ID 已移除时，只有剩余归属、清单和正文均有效才视为已释放，不重写共享文件。
- 关闭确认须区分未创建子进程和已创建但未取得启动确认。启动中不得提前报告已关闭。已登记的子进程均已退出但没有本次实例身份时返回 `unconfirmed`。
- 仅当原安装尚未完成且无宿主配置条目时，Worker 才能在确认后接续安装并接手本次清理。临时接入取消时先登记待清理再撤权。待清理时禁止改写 Hooks，暂挂、待清理及恢复失败时暂停定时同步。
- 暂挂和恢复失败使用独立扫描状态，扫描不能写入忽略决定。用户明确确认重连后才能变更原凭据。普通同步撤权允许选择暂挂安装。临时 MCP 配置按安装记录的解释器核验，历史打包命令仅在同安装、同目录、完整配置匹配时允许接入迁移。

- 普通第三方 MCP 直写须由服务核验安装、主体、宿主与固定项目。`sync/engine.py` 仅从已授权的 `ImportItem.kind` 绑定来源，`session_turn` 仍走抽取。纯项目画像由普通第三方 Hook 在独立的有界查询中按作者和完整 Scope 复核，不能放宽共享查询的排除条件。
- 同一 TurnKey 的场景、任务与绑定在 SQLite 写事务中校验。冲突不覆盖原 pending，后续 capture 必须匹配原场景摘要。显式任务绑定仍可通过 assign_pending_task 更新任务。已写操作保留摘要，原始请求过期后仍可核对重试。
- 各平台的独立本机服务、后台扫描和本机 Portal 接入子进程均以记忆数据目录为工作目录。服务启动、重载和内部子进程按服务切换前的目录解析相对数据库路径和 Markdown 根目录，不改写配置。普通 Python 子进程从服务代码所在位置加载模块，禁止将可写数据目录自动加到模块搜索路径。导入模块、进程内调用和前台 CLI 不切换工作目录。
- Swarm 的 `complete-task` 只登记当前已绑定轮次的完成意图，待本轮 capture 提交后经正常 `continuity_task(close)` 更新任务真源。完成意图随冻结请求持久化；关闭失败保留非终态操作，恢复先查正文回执，再重试关闭，不重写正文。登记完成意图后不允许该轮切换任务。文档分类只决定记忆类别，不判定任务完成。
- 完成意图成功登记回执包含 success、completion_pending、task_id 和自动更新说明，不返回登记时的 open 状态快照；不能为改善文案而在最终记忆提交前把任务真源改成 closed。

- WorkBuddy 在打开文件前按来源区分授权。用户及已授权项目记忆目录的 `MEMORY.md` 属于 `fact`，`USER.md` 和 `*_memory.md` / `*_memery.md` 画像缓存属于 `profile`，记忆日志属于 `daily_log`。默认模板、缓存版本、时间与原始 JSON 不参与记忆切分和摘要。
- WorkBuddy 的安装根与个人文件目录分开处理。存在唯一 `user-<ID>-personal` 时优先读取其中的用户文件，按文件回退到旧版根目录，画像缓存按账号 ID 匹配。多个个人目录时不可自行合并账号，跳过账号数据并将相关范围标记为不完整。
- WorkBuddy 的个人画像保留带账号的相对路径。跨路径迁移旧整文件画像须核对拆分前的整份正文摘要，扫描不完整或写入未确认时保留旧引用。项目条目和保留的标题标识均使用当前扫描根，父目录扫描不得代读嵌套项目。
- Portal 的 WorkBuddy 工作区发现只产生导入候选，不扩展常规扫描或自动接入。本机 Operator 在来源探测进程中列举候选。服务端按安装核对来源 ID，预览只读所选范围，确认时复核来源并保存授权。重试不得扩大原范围。

- 任务记忆页优先绑定当前安装令牌对应的已登记固定项目；没有可信安装绑定时仅使用显式 HTTP 宿主配置。浏览器不能自选项目。目标 Operator 页签在签发时固化项目，后续每次任务请求复核安装连接状态、令牌、主体和项目，失效或项目变化返回 403，不静默切换。本机 Operator 凭据保持 USER 角色，只有独立安装标识命中和浏览器入口同时成立时才由宿主提升；仅真正未绑定目标的独立 Operator 聚合当前组织全部已登记空间，同组织单条 update/delete 可用，提升不作用于 add、batch_update、配置或 Agent 接入。
- Swarm 场景的 Portal 整理、画像和状态查询复核安装项目，并沿用画像定时任务的项目身份。
- HTTP MCP 按安装令牌认证，使用对应安装记录的宿主标识作为记忆的来源应用。connect 写入的
  continuity connector 固定携带 `source_app=<host>`；continuity 单条与批量写入使用该值。
  新接入路径必须显式携带来源；本地 MCP 和 hook 从安装记录/策略注入 host。普通
  add/batch_add 不按旧 `host-<16位小写十六进制>` 安装 Agent ID 做写入归因；格式兼容
  只用于历史读取。个人记忆仍按 HTTP 实例的固定个人主体读写。
- 固定个人 HTTP Portal 的导入与 MCP 写入共用宿主装配的个人范围。历史来源使用服务端探测生成的不透明键，不依赖来源安装或令牌。预览和确认按源目录复核，导入授权与 CLI 同步授权分开保存。批次和账本按来源和目标 Scope 分区；源端消失的条目默认保留。同摘要的已导入条目仅在账本引用的输出全部确认不存在时可补导，仍存的遗忘或历史版本保留原状态。状态查询只读批次及账本，不读取宿主文件。
- 默认 Local 文档 / SQLite 装配中，Operator Portal 将历史导入 `local.org`、`local.default_space` 对应的共享 `Scope(org, space)`，文档 `project` 为空。预览只读，确认复用现有 Operator `USER` 身份和本机空间维护，不签发导入令牌，不读取目标安装或申请其锁。默认空间必须已存在且活动；只为缺少成员记录的 Operator 补充 `CONTRIBUTOR + NONE`，已有角色不变，不授予治理权，也不创建缺失空间。写入沿用标准 MemoryAPI。来源应用由历史来源记录。
- 共享导入只展示目标空间、数据类型和数据去向，`profile` 单独提示；普通导入、重新提取、失败重试和未知项重导都不查询、展示、保存或比较成员快照，成员变化不使导入计划失效。任务与授权按项目和来源分区；断开第三方接入不等待或撤销导入，Operator Portal 仍可查询任务。共享输出使用 `data/local_sync.db`，Portal 来源使用稳定的 `portal` 账本命名空间并与 CLI 共用空间锁及引用表。旧私有导入不迁移。
- Windows 首次初始化为缺失的 `root` 和 `data` 创建当前用户私有目录；已有目录不自动修复。Windows Local 历史导入分别核验实际访问的任务库或账本及其父目录、存在的 SQLite 附属文件，正常缺失不报错，拒绝重解析点。目录归当前用户，数据库及附属文件 Owner 允许当前用户或内置 Administrators，DACL 只授予当前用户。查询不建库或表；确认完成数据库初始化与复核后再创建任务。列表和选项在存储不可用时保留来源，显式操作返回 `AgentImportStorageError`（403）。后台失败时任务库可写则记录中断；不能完成收尾时须修正存储问题并重启服务，由初始化恢复，不自动重跑。
- Portal 批次重试沿用原来源授权，在账本中筛选该批次仍处于 `retryable` 且摘要未变的来源。重试继续通过冻结计划校验，不扩大来源范围。批次单独记录新建记忆输出数，来源条目数用于详情。
- 同一服务用共享活动锁串行执行 Portal 导入，确认后的批次先持久化为 `queued` 再进入 FIFO；其他来源和目标值可继续预览并排队，同一来源键与目标范围已有待办时拒绝重复确认。执行时才更新批次开始时间并统计本批账本进度；轮到任务前复核来源、授权、目标范围和去向，变化置为 `changed` 或 `interrupted`。重启无法恢复等待计划，未执行批次标为中断，不自动重放。Portal 断开会设置待执行热重载；`reload_pending` 后拒绝新的导入确认并返回 `AgentImportReloadingError`，已有队列任务继续完成，排空后才关闭旧运行时；只读选项、预览和状态查询不被一并禁用。进程退出仍沿用关闭规则。
- 相同 `plan_id` 重放返回已有批次。其他计划重复确认同一来源和目标的待办时优先返回 `AgentImportBusyError`；热重载待执行后拒绝所有新确认并返回 `AgentImportReloadingError`。本机来源探测失败或输出无效时，选项查询仍返回可用的任务，预览和确认将 `SourceProbeError` 转为可重试的 `BackendError`，出队时记为 `interrupted`。出队探测确认来源消失或范围变化记为 `changed`。计划变化日志只记录批次、宿主、固定原因或差异计数。
- Portal 正常关闭中断运行中批次时复用 `interrupted` 状态，最终计数取账本进度。关闭控制信号不得计入条目失败或来源截断；预览与执行确认的来源截断按来源标识合并去重，内部标识不进入任务响应。未开始条目保持未处理，只有账本确认的 `retryable` 来源可进入批次重试。
- Portal 会话重抽复用已授权来源的 `session_turn` 能力与冻结计划，只选择摘要未变的已处理会话。确认无输出的写入在账本保留已有输出引用，结果未知的条目仍按原回执流程处理。Codex rollout 按 JSONL 事件流式读取，不因整个文件超过 2 MiB 跳过；单个事件超过 16 MiB 时保留之前的完整轮次，停止读取该文件并标记来源范围不完整和读取受限，继续扫描其他文件。完整扫描的条目标识和摘要规则不变。
- Portal 预览使用候选授权和只读账本，确认后才保存 Portal 导入授权。预览与扫描后复核始终核对已持久化授权未被并发修改；未保存的候选范围不参与该比较，确认时再以旧授权为条件保存，执行阶段核对保存后的授权。写入时使用与 CLI 同步共用的来源执行锁，安装锁仅用于接入和 CLI 同步的安装边界。Local 等待共享 FIFO 队列清空后热重载，状态接口以 `reload_deferred` 明示，接入流程不得把它当失败，也不得用旧运行时状态确认新连接；接受 deferred 前仍须校验 `instance_nonce` 与 discovery 一致。状态中的任务列表按当前目标范围过滤，不暴露其他目标的批次。
- Markdown 扫描区分待写入条目与仅保留旧来源标识的标题。仍存在的裸标题不参与新写入，但可阻止旧同步输出被镜像判删。DSH 旧共享安装的导入标识与单卡断开标识分开。
- DSH 官方会话按配置根共享，同一配置根的卡片使用一个来源键，不依赖接入、断开或安装标识；其他宿主按规范化探测实例生成来源键，WorkBuddy 项目级安装复用同 edition 的用户级历史来源。完整扫描结果按来源键计数，只有恰好一条 `found`、带历史根与可导入类型的结果才标记来源可导入；计数先于卡片去重，`suspected`/`not_ready` 不能单独开放入口，与 `import_sources()` 的解析条件一致。页面只对 `history_importable` 为真的卡片显示导入入口，任务关联仍保留来源键。DSH `not_ready` profile 可复用同根另一个唯一 `found` profile 的来源；来源未接入或已断开时仍可导入。预览和确认重新探测来源；路径或可选范围变化时要求重新预览。历史安装的单卡断开规则独立于导入来源。CLI 扫描仍只给首个 profile 分配会话来源。
- Portal 导入确认在活动锁外探测宿主。重新入锁后先返回并发确认已创建的批次，否则复核活动状态、计划、导入授权和来源范围。创建任务、保存授权和入队共用活动锁，入队成功后才移除计划。入队失败时将已创建的批次标记为中断。不能用其他来源替代已预览的来源或 Operator 绑定的写入目标。
- `PathView` 将路径解析或读取异常记入 `ScanReport.read_failed`，正常越界拒绝不计入。`ImportSource.incomplete` 汇总主扫描和 WorkBuddy 社区版项目扫描的读取失败与截断，不参与 `source_id` 计算。扫描不完整时，Local 子进程和 HTTP 进程内探测若无法解析来源、匹配预览指纹或核实已选根目录和类型，按探测失败处理。范围匹配时继续原有授权和计划校验。
- Agent 接入目标是提供当前 Portal 的记忆实例。本机服务的管理页使用自己的服务目录；宿主可签发绑定一个已连接安装的 Operator 会话，该会话仍登记为 `USER`，记忆页改用目标安装自己的有效令牌和项目范围，而扫描与接入只按本机 Operator 身份授权；固定个人 HTTP Portal 的管理器使用实例专属安装目录，服务启动后恢复该实例的自动接入授权。逐个接入和定期扫描共用工作进程和授权检查，凭据只可在当前 HTTP 监听端口通过专用回环入口读写个人记忆。进程内 SDK 和未授权管理的会话只读取支持清单。
- 单次扫描允许在全新目录上运行。首次服务初始化需用户在接入或开启自动接入时确认，沿用 CLI 的初始化流程、模型和文档目录默认值。
- 可扫描的客户端在接入时须通过 MCP 握手并返回记忆读写工具，写入后的有效配置须与通过验证的启动命令一致。旧安装在 Portal 显示「待验证」。显式验证重新读取目标配置，保留安装令牌、宿主配置和定期扫描授权。
- Codex、DSH、Hermes、WorkBuddy 重连可恢复/清理同一 Local 服务目录中已移除安装遗留的标准 MCP 配置，以及指向平台旧默认 Local home（Windows `%LOCALAPPDATA%\jiuwen-memory`，其他平台 `~/.jiuwen-memory`）且该旧目录中安装也已不存在的标准配置：旧安装 ID 须符合该宿主生成格式、旧安装目录确实不存在，启动参数及环境字段须为标准本地桥接形态。其他目录、旧默认目录中仍有安装、HTTP 配置、访问异常或自定义字段均保留原状或冲突（WorkBuddy 同文件下不满足条件的其他 `jiuwen-memory-*` 条目继续保留）。陈旧条目识别、旧版无服务目录条目的迁移引导、WorkBuddy 合并与接入预检归属比较及回滚归属核对均忽略宿主补写的等价默认字段（`enabled: true`、`disabled: false`、`transport: "stdio"`），替换令牌与写入前复核仍精确校验原始配置，WorkBuddy 回滚仍按记录快照比对其余内容；Hermes、Codex 回滚与 DSH 有快照时仍精确比较整个条目，不放宽删除条件，其他修改保留并上报；WorkBuddy 回滚时受管条目已从有效配置中删除视为该条已清理，不改写文件。接入预检与合并阶段按同一标准判定，可恢复/清理的标准死注册不进入替换清单、无需确认，其关联的失效 Skill 归属与标准 hook 归属按同样判据同步清理（重连关闭 hook 时也只移除失效旧归属，不写回新 hook）；仍有安装、自定义或归属不明的条目继续进入替换确认。恢复记录保存旧安装 ID；Skill 层在原有内容摘要核验和文件锁内，将确认失效的旧 ID 归属转给当前安装，保留其他安装归属，失败仍按快照恢复清单；Codex 开启 hook 时只移除该旧 ID 的标准事件命令，保留其他回调及用户修改；DSH 开启 hook 时仅对已确认失效且为本机 `local` 托管的旧记录移交重叠 profile 归属并继承其 `added_profiles`（部分失败只登记本次新增且未撤销的 profile，不提前裁剪旧归属；验证失败时按 profile 回退本次移交，保留并发接管的归属，仅卸载本次新增插件），保留未重叠 profile；DSH 通过 `HostSpec.retired_cleaner` 声明旧托管插件清理端口，禁用 hook 和断开时沿用记录的配置根，重试清理限于原始 `owner_profiles`。托管插件目录暂缺、卸载失败或断开时 Hook/MCP 加锁失败，保留对应条目并标记 `cleanup_status="incomplete"` 供 CLI 与 Portal 提示重试；DSH Hook 断开回滚在锁内复核归属，记录缺失时只允许查询，确认原 profile 的托管插件已不存在后才能解除其占用。DSH MCP 合并、验证和回滚共用唯一条目判定，回滚仅删除未改动的非定向 `insert` 条目。
- 旧版 MCP 若只有 `JIUWEN_MEMORY_INSTALL` 而未记录服务目录（Hermes 还可能使用裸 `python`），不能仅凭当前目录缺少旧安装而认领。标准旧形态在发生配置冲突时返回 `legacy_host_config`，CLI 和 Portal 提示先备份并核对原服务记录；用户确认旧连接已废弃且属于当前服务后，手动补充真实 `JIUWEN_MEMORY_HOME` 和解释器绝对路径，再按正常恢复规则接入。需要替换归属不明的旧 MCP 时仍先取得替换确认，确认后只替换本次展示的同名记忆配置。不改写有歧义的 hook 或 Skill，不删除记忆数据或安装目录。
- Portal 单次扫描和手动接入由获准管理的用户逐次触发，不授予持久扫描权限。定期扫描将发现快照写入 `run/agent-discovery.json`。单次扫描不新建快照。已有有效快照时，完整的单次扫描在授权锁内刷新快照，读取失败或扫描截断时保留原快照。Portal、CLI 和定期扫描统一按探测开始时间排序，时间相同时按同机高精度计数器排序。写入快照和选择页面展示结果共用此顺序，先开始的扫描即使后完成也不能覆盖后开始的扫描结果。手动接入在工作进程重新核对所选实例，单卡授权独立于定期扫描与记忆同步授权。断开按所选安装记录的原目录清理，已删除的配置文件视为清理完成。显式重新接入可恢复该实例并换发令牌。
- Portal 单卡 `connect`、CLI `connect` 和前台交互扫描先只读检查所选实例的 MCP、受管 Skill 与旧 Jiuwen hook，并返回统一的 `ReplacementPlan.items`。没有冲突时直接沿用原接入；发现旧服务、用户接管或修改、缺少有效 Skill 清单、归属不明或多条历史时，Portal 返回 `replacement_required` 且不创建安装、令牌或宿主配置，用户确认后携带完整计划的 `replacement_token` 重试；CLI 显示同一清单并仅在终端明确回答 `y`/`yes` 后继续。取消、终端结束、非交互调用、`--yes`、后台扫描和 dry-run 都不是替换授权；多个实例逐个确认，拒绝一个不阻止其他实例接入。
- 确认只覆盖用户已经看到的完整计划。确认期间不持实例锁或文件锁；重试在锁内重新核对实例、旧记录受影响范围和全部层条目，配置变化时重新确认或保留冲突，不能用一个布尔值覆盖新增项。宿主写入器在自身文件锁内再次核对所属层清单。确认后的执行是一次跨层事务：MCP、Skill、hook 全部写入并验证成功，且包含有效条目的 `connected` 记录成功落盘后才提交；`merge()` 返回或单层验证通过不是提交点。任一层写入、验证或最终登记失败都恢复本次涉及的配置、插件原目录与字节，不让临时备份提前删除；提交后才丢弃备份，清理失败不得回滚连接。Hermes 插件计划绑定实际内容与受管凭据摘要，执行前变化时拒绝旧确认；回滚在插件锁内只清理本次发布或恢复本次移走的目录，目标被其他 profile 的写入改变或恢复失败时保留现有目录和旧备份并报告未完成。其他配置、旧记录、令牌和记忆不删除。若恰有一条 `connected` 记录，且完整计划中的内容都是它当前有效登记的内容，该记录就是当前服务连接；同实例遗留的旧 `disconnected` 历史不得让它再次弹替换确认。
- 若所选实例只有一条 `disconnected` 安装记录，且当前 MCP、Skill 和 hook 的内容与它保存的受管内容逐项完全一致（共享 Skill 中其他活动安装的所有者也属于合法集合），用户明确点击接入或交互式前台确认可直接完成上次未清理的清理并复用安装 ID、换发新令牌，不再询问。Portal `enable`、定时自动扫描、`scan run --background`、`scan run --yes`、无 TTY 前台扫描和 `scan include` 后的自动路径对任何非空替换计划都返回 `needs_confirmation`，包括 `known_residual=True`，不能借残留捷径自动改写宿主配置；多条断开记录、身份不明、内容被编辑或出现额外受管项也进入同一替换确认。只有 Portal 单卡 `connect` 和真实存在可交互确认回调的前台 CLI 扫描向共享判定授予 `allow_known_residual_reuse=True`，不得从 `background` 或 `--yes` 推导该能力。自动路径需要确认时返回 `replacement_required` 和含探测目标的 `confirmation`，不修改宿主文件、不创建安装、不累计 `failures`/`manual`，等待用户随后显式 `connect`。真实接入与状态派生共用 `replacement_needs_confirmation()` 和确认构造：状态一次只返回首个待确认项，确认并接入后下一轮继续。CLI 后台等待确认返回退出码 `0`，前台等待确认表示本次接入未完成并返回非零，两者都不改变失败计数。Portal 只缓存手动 `connect` 的确认和 `replacement_required`；自动扫描确认始终由当前授权与最新快照派生，关闭自动接入或撤销授权后自然消失，手动确认不受影响。`HostConfigConflict` 及不可解析错误映射到已有可见 issue，不能静默当无计划；只有目录失效的 `ValidationError` 跳过当前候选。派生上下文按“显式环境 > `_restore_host_home()` > 授权单 `JIUWEN_*_HOME` > 默认”解析，不修改 `os.environ`，不使用授权单原生键；退出后恢复。
- Swarm 自动恢复在换发令牌或写宿主配置前复用同一只读替换检查。只有原安装、项目、接续配置与恢复授权仍有效且差异属于可替换宿主项时，状态才从待恢复记录派生 `operation="restore"` 的确认；启动路径不自行确认或把待确认记为 `restore_failed`。用户确认必须按原安装 ID 定向恢复并提交当前 `replacement_token`；锁内重新生成计划，token 失效或配置再次变化时不写配置并返回最新计划。有效确认复用 `step_hosts(replacements=...)` 完成原恢复，保留安装 ID、actor、项目、同步、Hook 和恢复授权；取消不产生写入。普通无参数重试不能授予替换确认，一个待确认实例不阻止其他实例恢复。
- 用户明确确认替换并成功接入后，删除同宿主、同实例下已被完整替换的全部 `disconnected` 安装记录目录，不再按 MCP/Skill/hook 分层保留混合记录；其他实例、当前有效安装以及被其他当前安装共用的 Skill 所有者不受影响。删除失败不回滚当前连接、不撤销令牌，DSH 保留可管理的当前连接，不持久化上次确认；交互式 `jiuwen-memory cleanup <install-id>` 只删指定旧记录的计划，重新核验三层配置，非交互 CLI 不删除。无活动连接时，含 `cleanup_status=incomplete` 的断开历史仍允许显式接入进入只读预检。此后正常断开留下未清理的同名配置，重连只看到当前安装记录，不会再次询问；文件又被其他服务替换、被用户修改、出现额外受管项时才回到确认或冲突。

- 一个数据目录只跑一个服务进程：启动锁 + 发现文件 + nonce 探活；服务在启动成功后把实际端口记录在 `run/preferred-port`，重启优先复用，端口被占用时回退到系统分配端口。发现文件始终是客户端解析实际地址的唯一入口；reload 保持端口、nonce 和 Portal 浏览器会话注册表，空闲退出还需确认没有活动租约、在途请求、Portal 操作、导入队列或待执行重载，也没有后台扫描进程。重载期间继续跟踪原扫描进程。
- Portal 模型配置只允许本机 operator 或已连接的 JiuwenSwarm 安装；模型配置覆盖写入 service.yaml 旁的私有版本化数据库，并由当前 Runtime 热应用。Swarm 全局默认模型写入 service.yaml，凭据经私有数据库加密保存；会话模型只用于当前 capture。
- 本地连接遇到连接建立失败时重新发现服务并重试一次；已发出的请求超时不重试，避免写入结果未知时重复提交。
- POSIX 上数据目录只对本人可见：`init_home` 新建的 root/run/installs/data 为 0700；服务启动时 `harden_private_paths` 再把这四个目录收紧为 0700、`data/` 下已有文件收紧为 0600（兼容旧版本创建的目录），并把进程 umask 设为 077，之后服务写出的所有文件（含 SQLite journal/WAL 与 Markdown 文档目录中的文件）都只对本人可读；`TurnStore` 打开时把数据库文件设为 0600。Windows 不设进程 umask，`harden_private_paths` 的 `chmod` 也不修改 NTFS ACL；Local 数据目录的初始化与前述 Windows Local 导入规则分别只创建缺失目录或只读核验导入路径，服务启动本身不为既有 Local 目录修复 ACL。Windows Local 导入新增的目录创建和 SQLite 文件核验接口只接受 Windows 调用，其他平台直接调用须在转发前明确拒绝，现有 POSIX 存储路径不变。宿主配置文件（如 Codex `hooks.json`、WorkBuddy `mcp.json`、Hermes `config.yaml`）解析失败时一律报错，不得当作空配置覆盖；WorkBuddy JSONC 使用对应解析器，不能按严格 JSON 误判。`maintenance/*.secret` 是同一系统账号信任边界内的一次性空间维护授权：只接受普通 0600 文件，变更前原子领取，不能当成跨用户凭据。
- 令牌摘要为准、令牌文件为准：`installs/<id>/token` 是唯一凭据来源；安装记录只是进度缓存，任何一步可安全重跑。
- `connect` 的 capture/project 与 connector 写入是确认后的候选策略：确认前只生成临时安装/令牌，不更新安装记录或 connector；已连接安装取消重连时保持原连接、原令牌与原策略不变。确认前任何异常也不得把已连接安装改成 `installing`，否则下次取消会误删原连接。
- 安装令牌主体只带身份（org + user/agent），space/session 必须为空；项目是每次调用的 target 维度。唯一例外是 `migrate` 用 `allow_scope=True` 登记已核实的完整旧主体，否则 owner 指纹与原绑定无法匹配。
- 普通 Swarm 会话 Hook 按请求级 project 校验安装空间，在召回预算内独立读取空间内用户画像和 scene.project 的业务项目摘要。Work 空项目预读 Dreaming 画像和根目录的个人长期摘要，不用安装空间名代替业务项目。Team 按可信群体坐标分别预读项目和团队摘要。普通记忆和任务空间补充召回独立保留。绑定任务后仅普通文档检索使用 scene.project，任务作用域不变，无场景宿主沿用空间名。场景解析负责项目键安全和 Team 坐标一致性，不得用业务项目覆盖授权空间。
- 普通 Swarm 会话 Hook 在非 team 场景下经独立有界 `RecallExecutor` 并发通过标准 API 入口显式补查 `Scope(org, space)`（授权空间保持安装空间，`coords.project` 取 `scene.project` 收窄，空业务项目不下推坐标且不回退空间名；保留内核对无项目共享记忆的可见性；排除凭据/`team_memory`/`user_profile`、受 `profile_timeout` 限宽且无权限或超时自动降级，Runtime 关闭前统一 drain）以合入同项目空间任务记忆；绑定任务的 Swarm 会话 Hook 通过 `HookScene.start_task_profile` 将非凭据 `USER.md`（team 场景经 `bind_collective` 走 `collective_target="profile"`）与 Dreaming `user_profile.md` 分别提交至独立有界执行器并与 `_search` **并发**执行（不经 `asyncio.run`、共用同一 2 秒召回截止时间、任一路超时保留另一路结果、主检索超时时以零额外等待收割已完成的画像并返回降级视图、启动异常就地降级为无画像而不冒泡破坏召回、不原地修改 `view["items"]`），去重追加进任务视图并纳入 `injected` 写回过滤（后台轮次跳过）。
- Hook `_search` 在任务与普通路径统一排除 `is_credential="true"` 。有场景的绑定任务由 `HookScene.resolve_recall_project` 提供普通文档的项目坐标，空键不下推；无场景时沿用空间名，查询纯空间 `Scope(org, space)` 时额外排除 `team_memory` 与 `user_profile`（避免多成员空间跨用户泄露个人画像）；`_trim_view` 严格守住 16 KiB（`VIEW_BYTE_LIMIT`）字节上限——超限时按三段优先级裁剪：先裁诊断与结构辅助字段（`trajectory` → `view_meta` → `paths`），再从尾部裁剪 `items`（常规超预算时完整保留通道 `errors` 与业务 `gaps`），仅当 `items` 清空后仍超限时才依次裁剪 `errors` → 非 `budget_exhausted` `gaps` → 兜底最小视图。

- recall 不能阻塞宿主：2 秒超时、16 KiB 预算、失败返回空视图；慢搜索进入有界执行器（并发上限 + Runtime 关闭前 drain），超时只结束等待，不无限起线程。capture 以回答摘要识别同一轮，不依赖已过期的 pending；同轮回答不同返回 `conflict`，永不写第二次。
- Work/Code 的项目共享召回只在默认 Local 文档 / SQLite 装配开放，并逐次复核安装、项目和调用主体。显式 HTTP 与 Hook 场景召回共用同一准入判断；不允许时 Hook 只查原私有 Scope。HTTP Server 用独立的有界执行器同时准入私有、共享两路；没有两个槽就不启动任何一路并返回 429，不排队或串行回退。两路都结束后仍按私有、共享顺序沿用原权限和错误优先级，再按原名次规则去重截断；Hook 的召回执行器不承载这类请求。关闭先拒绝新双查并等待已接受任务实际完成，之后才允许关闭当前 Runtime。
- JiuwenSwarm 绑定轮次使用安装宿主标识和已校验项目作为来源及文档坐标。文档分类只选择日常或长期记忆，结果在首次写入前随请求持久化，恢复沿用。
- 写入是否发生只由操作记录说话：`prepared` 可能已执行，`unconfirmed` 不等于未写；未写只有绑定校验失败或没有待写记录。
- 回执/refs 回显必须逐个做读权限校验；无权限只回状态，不回正文、refs 或 operation_id。
- 恢复经安装自己的令牌走正常 PEP；不得用系统身份或跳过授权直接写。令牌缺失或 401/403 时只做内核只读回执核对：partial/unknown 在撤权后转 `stopped`，并保留原回执的 operation_id/refs；网络异常、409、5xx 是临时失败，只刷新只读回执并下轮重试，绝不能转终态。每次 Runtime 装配单独持有恢复线程的停止事件，关闭 TurnStore 前先停线程并 join。操作推进锁按操作 ID 进程级共享，只在终态（committed/rejected/stopped/expired）释放；非终态锁保留到操作终态。推进/重放前先查内核回执：已提交不重写；partial/unknown 按 `retry_action` 在仍有权时推进，权限失效则停止。
- `connect`/`migrate` 对 `service.yaml` 与安装记录的读改写必须持同一文件锁；`service stop` 必须先探活并比对 `instance_nonce`，过期发现文件只清理不 kill。
- 每轮定时同步线程持有独立的停止事件，服务重载不能让旧线程使用新一轮事件。停止后在下一安装及后续请求前退出；已发出的 HTTP 请求不强制取消，返回后不再继续调度。
- CLI 同步预览使用只读 `SyncLedger` 且不申请安装锁或空间写锁，不创建持久账本。实际 CLI 同步由 `/local/sync` 显式接收幂等 task ID 后返回 202，未传 task ID 保留同步 HTTP 200/409 协议。服务线程池执行后台任务，`/local/sync/task` 只允许原安装令牌查询其任务；状态和来源条目处理进度（包括跳过、受阻与失败，不代表成功写入数量）写入私有 `local_sync_tasks.db`。CLI 等待任务终态，也可用 `sync task <host> <task-id>` 恢复轮询。worker 开始及逐项写入边界重新核验安装、当前凭据撤销/轮换状态和完整同步授权；重复 task ID 必须匹配安装及 plan ID，计划消费后合法重提仍返回原任务。服务重载先停止受理并取消排队任务、等待运行任务结束，再关闭 Runtime；进程异常退出后遗留的 queued/running 任务标为 interrupted，禁止自动重放。实际同步、恢复、人工处理、镜像写入/删除和撤销清理仍保留写锁；安装锁、来源锁或空间锁忙时传播 `ConflictError`：同步入口返回 HTTP 409，已返回 202 的任务以 failed/ConflictError 和 result.retryable=true 报告。锁忙不消耗冻结计划，新 task ID 可复用原 plan ID，重试时继续复核来源和授权；PlanChanged 要求重新预览。
- 同步先授权后读文件：`SyncGrant` 固定来源根、类型、目标空间、镜像删除与授权版本；读取器只经 `SourceAccess` 打开文件，路径必须解析在授权根内，类型必须已授权；`/local/sync` 不接受请求体自行扩大范围。`sync` 的账本身份包含来源根与目标空间；`sync_source` 记录 `writing/retryable/ok/unconfirmed/cleanup_pending/abandoned`，`sync_output`/`sync_ref` 记录输出归属与逐来源引用；`space_lock` 串行化同一空间的写入/清理，`recover_source` 只读核对单条写入，`recover_space` 在空间锁内登记恢复结果并按条件执行待清理项（仅支持原子条件删除时可删，否则保留并记录原因），`cleanup_pending` 只做幂等收尾、不重复登记回执引用；`resolve` 须先核对安装归属、目标空间与授权范围（越界或不存在统一返回未知操作，不泄露跨安装信息；已撤销授权仅允许 `abandon`/`discard`），并强制状态转换（已完成操作重复同一选择幂等，冲突选择返回 `ConflictError`，`cleanup_pending` 禁止将 `pending_refs` 重新挂接为正式输出）。判删只在完整扫描的范围内进行，不能按整个安装推断源端删除。同步写入只走内核标准 `add`：归属键 `sync_created_by` / `sync_initial_digest` 与其他来源键一样放进 `system_metadata`，不另设端口；恢复时先查 `supports_operation_receipt()` 再探测 `operation_receipt`。只有完整内核回执才能确认未知写入，不得用按操作标识查到的部分输出推断成功，且新输出的 `initial_digest` 只能取自回执提交时的 `units` 快照（缺少快照时置空禁止自动清理，不得读取当前正文回填）。输出归属、引用、待清理项、输出清单和来源终态在同一账本事务中提交。
- 完整同步计划和 Portal 待写计划复核时，预览后受阻的已批准条目仍按当前扫描正文复算摘要。该摘要仅用于比对，不能加入待写列表。来源缺失或正文变化时仍拒绝执行。
- Portal 未知项通过 `SyncLedger.unconfirmed_sources` 只读查询接口按授权根和类型从本入口账本获取，不绑定最近批次，账本不可用时 `options.unconfirmed_count` 与终态 `job.unconfirmed_count` 统一返回 `null`（不伪造为 `0`）。终态保存授权范围内剩余的未知项数，与本次批次进度独立统计。普通导入预览把授权内未知项与常规新增、更新合并进同一计划，用 `replayed_unconfirmed` 报告实际匹配数；只有定向预览设置 `reimport_unconfirmed`。详情中的“重试未确定项”只选择未知项，可复用普通预览范围重新扫描，失败重试不能包含未知项。预览只读；确认后先核对回执，在空间锁内复核整份计划，已核实的历史写入不算本次新建。仅对原操作与来源摘要仍匹配的未知项，在同一个事务内查出并保护已知产物、解除本操作的部分引用并登记新 `writing`，保留原替换意图与旧引用。
- CLI 手动同步、定期同步、镜像写入和 Portal 导入共用 `SyncEngine` 的 `isolate_unconfirmed`。按安装、来源根、条目标识和目标空间隔离 `writing/unconfirmed`，保留原记录，其他来源继续处理。状态查询仍需识别源中存在的受阻条目。恢复后在空间锁内复核可能变化的待写和镜像删除范围，不能执行预览外的操作。同一空间有结果未知的写入时推迟破坏性清理，只有当前授权确有清理受阻才标记 `deletion_deferred`。暂缓时仍要核对原计划中的删除候选，范围和内容未变的写入继续执行，待删输出及引用保留。
- 获得授权后，探测器通过 `PathView` 查看用户目录和文件名。Windows 桌面客户端尚无配置特征时，`hosts/windows_desktop.py` 按产品名或已知安装项解析实际可执行文件。DSH 桌面版通过程序确认，WorkBuddy 通过安装包清单的 `dataFolderName` 确认社区版。每次扫描重新从当前进程环境、标准安装目录、Windows 用户及系统持久化 `Path`、授权后的 macOS 标准 Applications 应用包元数据和规范化实例的 `launcher_overrides` 解析启动器，不沿用长期进程启动时的值；仅将解析到的本地绝对路径用于实际命令。macOS 应用包只读取标准目录顶层 `.app` 的 `Info.plist`，每个文件最多读取 1 MiB，并校验产品标识和包内可执行文件，不递归应用内容；超限或畸形文件只记录跳过，应用包只是安装观察证据，配置未初始化时仍为 `client_not_initialized`。配置、会话和锁文件只能证明配置痕迹，不能单独证明安装，统一报告 `installation_unverified`；用户指定启动器只提供 `LauncherOverride`，不写入安装证据且不进入后台自动接入。`ProbeResult.auto_connect_eligible` 用于扫描结果和内部发现快照，不进入公开卡片；后台扫描不得消费为假的候选，从快照恢复待替换状态缺失该字段时按 `false` 处理；用户明确选择前台接入时可使用应用包证据或经 Host 身份校验的手动启动器候选。`launcher_overrides` 以 `host|config_root|profile|edition|scope|project_root` 规范化实例键绑定，CLI 只接受本地绝对且符合 Host 公共名称的可执行文件；普通 `scan.json` 使用 `schema_version`，旧版本不迁移且不静默重建，必须由 Operator 明确重新授权；不兼容版本中的 `host_homes` 仅作为非授权目录提示只读恢复，不据此扫描或覆盖旧文件。DSH Web 具备有效 profile 和安装证据即可接入基础 MCP，CLI 只用于需要它的插件操作；已发现应用包或 CLI 但 Web profile 未初始化时保留实例身份并报告 `client_not_initialized`，不能代为创建 profile。`probe_all` 在未授权时直接返回空。条目预算属于视图（`PathView` 内 `_seen` 累计、由 `list_dir`/`list_metadata_dir` 消费），超过即停止并列进 `truncated`；直接调 `list_dir` 的宿主探测同受约束，不得先列全目录再判断。`scan --dry-run` 只用内存里的临时授权扫这一次，不回写 `scan.json`（含 `allowed`/`extra_dirs`/`depth`/`version`/`launcher_overrides`），否则预览过的范围会被默认开启的 `auto_connect` 后台接入。自动接入只接 `found` 且 `auto_connect_eligible=true` 的实例，候选选择使用 `candidates(..., background=True)`；Portal 快照保留带识别证据的未就绪实例及原因，以 `not_ready` 展示且不给出接入目标，历史断开记录不能覆盖本轮就绪判断。本机常驻服务按 D14 启用默认 hook，HTTP 实例配置 MCP。自动接入从不自动开启同步授权或接管。扫描输出必须完整展示全部探测结果，并用 `connection`/`action` 标注接入状态与操作，保留 `found` 作为探测状态；展示与候选选择共用同一份分类快照，接入与确认只使用 `candidates` 返回的候选，不得因实例重新出现在展示列表里而自动接入已忽略、已断开或需手动处理的实例；接入执行阶段仍逐个实时复查授权与安装记录。交互中跳过一次只影响本轮，不写 `dismissed`；用户主动断开或连续自动接入失败仍限制后台自动接入。显式接入（含前台扫描明确确认重试）只清除接入前已有的忽略状态；同一次显式接入在入口采集一次忽略快照并向下复用（CLI 由 `connect` 入口采集，Portal 复用扫描侧快照，后台接入不采集），接入期间新产生的忽略状态保留并撤销本次连接，后台扫描不恢复。显式接入失败或取消保留原 `dismissed` / `manual`，扫描状态恢复或运行状态保存失败不回滚已完成的宿主接入，按部分失败报告，并分别以忽略恢复失败、运行状态保存失败提示对应恢复方式。恢复提示必须携带实际 `--home` 并按平台引用 key 与路径（Windows 提示明确面向 PowerShell 并使用单引号字面量）；`scan include` 接受已忽略/需手动处理的 key，或按与扫描相同的 covered-instance 匹配语义唯一匹配真实 disconnected 安装记录的 key。本机常驻服务的定期扫描只拉起独立的 `jiuwen-memory scan run --background` 子进程，不在服务进程内调用 `connect()`（connect 会触发 reload 并 join 调度线程）。前台扫描和 `jiuwen-memory portal` 都接受 `JIUWEN_*_HOME` 和宿主原生的 `CODEX_HOME`、`DSH_HOME`、`HERMES_HOME`、`WORKBUDDY_CONFIG_DIR`，传递目录时统一使用 `JIUWEN_*_HOME` 键。后台子进程优先使用当前环境指定的目录，再从扫描授权单补齐。
- 当前宿主能力矩阵（`hosts.CAPABILITIES`，列序：MCP / 自动召回 / 自动写入 / 记忆导入 / 会话导入 / 接管自带记忆）：Codex 为 `supported×5/unverified`；DSH 为 `supported/supported/supported/unsupported/supported/unsupported`；Hermes 为 `supported×5/unverified`；WorkBuddy 为 `supported/unverified/unverified/supported/supported/unverified`；JiuwenSwarm 为 `supported×5/unverified`，走原生 plugin。未核实不等于支持；目前没有宿主提供 `TakeoverWriter`，`takeover on` 一律返回不支持（退出码 3）。Codex 路径依次使用 `JIUWEN_CODEX_HOME`、`CODEX_HOME`、`~/.codex`；Hermes 依次使用 `JIUWEN_HERMES_HOME`、`HERMES_HOME`、Windows `%LOCALAPPDATA%\hermes`、`~/.hermes`。DSH 依次使用 `JIUWEN_DSH_HOME`、`DSH_HOME`、`~/.dsh`，操作 `desktop`、`web` 中已存在的 profile；Windows 首次启动前 desktop 缺失但安装证据有效时，确认接入后只创建 desktop，`web` 缺失时不代为创建。WorkBuddy 社区版依次使用 `JIUWEN_WORKBUDDY_HOME`、`WORKBUDDY_CONFIG_DIR`、`~/.workbuddy`；企业版使用 `JIUWEN_CODEBUDDY_HOME`、`~/.codebuddy`。两版分别识别、接入和断开，各有独立安装与令牌；未指定 edition 时只在仅一版存在的情况下自动选择。未指定 scope 默认用户级；`scope=project` 必须提供 `project_root` 并写 `<project_root>/.mcp.json`。Portal 不传项目路径，因此固定走用户级。扫描与接入共用这些位置。
- DSH 以规范化配置根和 `desktop`/`web` 为接入单位。CLI 不带 profile 或传 `default` 时枚举现有具体 profile 逐个处理，不再创建共享 `default` 记录。一个 profile 同时存在多个有效安装、活动旧共享记录或跨 profile 的保留条目时报告冲突；唯一活动连接旁的同实例断开记录只作为清理历史，保留当前连接的验证与断开操作，Portal 不返回旧记录清理入口。交互式 `jiuwen-memory cleanup <install-id>` 只删核验过的旧记录，按当前安装记录的 Hook 开关和 MCP 实际模式验证，不改写宿主配置或换令牌。无活动连接时只有断开历史仍给出重连操作，即使含 `cleanup_status=incomplete` 也先进入只读预检；以最近一条断开记录作为接入身份，唯一记录与全部受管内容一致才免询问复用，多条、变化或额外项走完整替换确认。已有单个有效接入时，显式重跑继续复用安装 ID 和令牌执行幂等配置验证与缺失修复，不跳过 `merge + verify`；显式参数变化不应用。所属 profile 的受管项被用户修改、来自另一安装或缺少 Skill 清单时，普通接入报冲突，明确确认后在同一事务中处理该 profile 本次展示的 MCP、共享 Skill 所有权和 hook profile 记录并验证，任一层失败恢复全部写前快照。旧共享 `default` 记录不再作为具体 profile 的有效归属或修复目标：仍处于 connected/installing 且占用 profile 时报告冲突，由用户使用现有断开命令清理后再分别接入；entries 为空的 clean disconnected 记录只保留为惰性历史，不参与占用、重连或 ID 复用，也不自动删除或改写。
- Hermes 历史会话授权到所选 profile 的 `state.db` 文件。会话读取用 `SourceAccess` 的只读事务，按会话 ID 配对消息，已授权的 `memories/` 根继续用于已有记忆。
- 接管（`set_takeover`）只在 hook 开启、能力为 `supported`、宿主提供写入器且该安装同步已完成时才修改宿主配置；安装记录 `takeover` 保存原值，`disconnect`、关闭 hook、重连关闭 hook、`takeover off` 时恢复，用户改过的值保留。
- 普通接入的宿主配置只增不删：MCP、Skill、hook 分层写入，每层把 `merge + verify` 视为一个事务；verify 失败时按 merge 前文件快照恢复当前层，随后只清理该层本次新增的进程内插件/profile。MCP 验证成功后立即 checkpoint；CLI 后续层失败不撤销已成功层，保证已有 MCP/Skill 仍有断开清理记录；HTTP Portal 首次接入在后续层失败时按本次 checkpoint 快照恢复并清除条目，不能留下使用已撤销令牌的配置。用户明确确认的替换先持有本次写前快照，MCP、Skill 和 hook 全部验证成功后才登记本次有效条目；任一层失败时恢复本次涉及的文件，不把替换项或新装 Skill/hook 留成已连接状态。Skill 的源、摘要、落盘和快照统一使用原始字节，避免 Windows 换行转换造成重连误判。合并写入保留其他工具条目，回滚只删本工具写的条目/本次写入且未被用户改动的字段，用户改过的保留并上报；安装身份包含 `config_root`，同一宿主不同配置根不得复用安装。DSH 记录实际覆盖的 profile，包含本次首次启动创建的 desktop；成功重连与原记录取并集，断开时只卸载这些 profile，本次创建的 desktop 仅在目录仍为空时删除；查询失败不得当成未安装。扫描、CLI 和 Portal 按配置根、profile、版别及项目定位实例，并按实际覆盖的实例取得同一组锁。
- Hermes 不再保留静默跳过已修改 Skill 的旁路。标准路径中的 Skill 与有效清单摘要不一致、缺少清单或含旧安装归属时，必须进入完整替换计划并取得用户确认；确认后覆盖为当前版本，保留仍由其他活动安装共用的所有者，取消或失败时保持原文件。后台、非交互和未确认路径仍以 `skill_config_conflict` 或等价冲突失败。受管插件记录实际内容与凭据摘要，只有与当前磁盘内容一致的历史残留才能免确认回收；缺摘要或已修改时回退普通确认，不阻断普通接入、验证或断开；开启 Hook 仍保留用户修改过的插件。
- `migrate` 授权只来自旧配置或可信导出；无法确认主体时 `unverified` 并列出损失。目标 connector 必须在启用且覆盖目标项目的候选中与已确认 actor 唯一匹配，否则签发前报错；保留每个旧 connector 的 actor/project/enabled。用户存量任务记录迁移前 owner，事件样本按关联 task 补齐 owner，只读比较同一任务迁移前后 owner；未解析 owner 的 403 不算成功，必须有当前主体的读取后备探针；写入探针必须在独立验证任务中执行并检查 close 结果，核对失败恢复原 `service.yaml` 并留下 `service.yaml.failed`。`space recover-admin` 经运行中服务的空间组件维护接口执行，不写第二套存储，也不提升安装令牌。

- DSH 探测的平台证据补充：Windows 的 `desktop` profile 需由注册信息确认桌面程序；macOS/Linux 无此注册信息时，已有 desktop profile 仍按配置痕迹判为 `found`。已有有效 `web` profile 时，可找到 DSH 命令或 Windows 注册的 DSH 安装都可证明 Web 就绪，基础 MCP 接入不要求 CLI；CLI 缺失只影响需要插件命令的 hook。只有 CLI 而 Web profile 尚未初始化时保留 `suspected` 实例和 `client_not_initialized`，不代为创建 profile。未授权时 `probe_all` 返回空，探测仍须遵守 `PathView` 条目预算，dry-run 不写入扫描授权。
- Windows 上 WorkBuddy 社区版需有安装登记指向有效启动器。启动器旁缺少清单时，优先在 `versions/<DisplayVersion>` 核验 `WorkBuddy-app.exe` 和版别清单。登记版本的程序缺失时，只在同一安装的 `versions` 直属目录中寻找更高的数字版本。仅以数字版本号命名的子目录计入 32 个目录的上限，超过上限时放弃回退识别。`.stub` 占位目录、临时目录和普通文件不占用名额。多个候选须由 `activation.record` 中的健康版本确定。程序和社区版清单必须位于同一个未重定向的版本目录内。
- Portal 的 `verify` 在宿主探测后始终返回本次扫描快照，包括宿主未发现和 MCP 验证失败的结果；Portal 据此刷新卡片，避免成功验证仍显示待验证或卸载后沿用旧的已接入状态。验证不自动断开连接，也不开启定期扫描授权。
- Portal 在空闲状态下，以本进程已发现的单实例和当前服务为范围，只读核对此前验证过的 MCP 配置。配置不再匹配时返回 `not_connected` 和探测目标，保留本服务的安装记录；接回沿用显式接入和替换确认。核对使用登记的配置根，不读取浏览器提供的路径，不启动桥接或改变扫描授权。

- 启动器公共名称由 `HostSpec.launcher_names` 声明，自动发现、手动校验、安装和 Portal 共用该声明；Hook writer 的 `available(install=None)` 与 `unavailable_code` 使用统一契约，安装编排不比较具体宿主名，只有实际依赖启动器的不可用情况报告 `launcher_unavailable`。路径展开、解析或可执行检查的错误统一返回校验失败。手动覆盖只用于实际消费该路径的 Codex、DSH、Hermes，CLI 和 Portal 共用 `""/.exe/.cmd/.bat` 扩展名规则；WorkBuddy 不接受无效果的启动器覆盖。前台 `scan run --yes` 可显式消费应用包或手动启动器候选，不覆盖 `auto-connect=false`；后台扫描仍只消费自动资格为真的候选。已有安装被本轮未就绪探测匹配时，卡片保留该实例的 `instance_target` 供现有 `set_launcher` 入口使用；目标只来自当前 Portal 进程快照，不能由磁盘历史快照或历史安装记录生成。Portal `set_launcher` 只解析当前进程快照，并在操作槽位、停止状态和 Worker generation 门禁通过后写入，Worker 未被接受时恢复原授权；保存不附带后台扫描授权。Swarm 只恢复原批准实例时仍向探测视图传入应用目录和该实例覆盖。DSH 诊断按实例实际解析的启动器判断。实例键的首个 `|` 后为固定顺序的实例字段，配置根可包含 `|`，解析时从右侧按字段数拆分。

## 与其他子目录的边界

内核（`jiuwen_memory/`）拥有授权、接续真源、存储与审计；本目录只做进程、发现、安装、hook 编排与迁移，不实现第二套授权。
Access 规则：本目录与 `jiuwen_memory_adapter/` 只能导入 `jiuwen_memory.api`，不得导入内核其他子模块（`tests/unit/api/test_access_api_boundary.py` 强制）。
宿主适配器（Codex/DSH/JiuwenSwarm/MCP）只翻译事件与转发；recall/capture 决策在本目录的 `hooks.py`。
Portal 共享工具（启动锁、私有目录、IPC）来自本目录 `locks.py`；Portal 自身不承载内核。

已连接的 Swarm 安装可通过 `/local/swarm/model-defaults` 同步视频理解与 ASR 的宿主默认配置。Portal 手动保存过的槽位优先，其他槽位继续跟随宿主。
