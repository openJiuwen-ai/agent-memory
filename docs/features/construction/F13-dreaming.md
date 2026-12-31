# F13 — dreaming：evolve 定时演进（三态分发 / 候选源 / 持续授权）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-11-05 |
| 影响范围 | `jiuwen_memory/api/memory_api_impl/dreaming.py`（DreamingCoordinator）、`common/type_def/candidate.py`、`common/type_def/filter.py`（t_ingest 入册）、`control/engine_impl/evolve_dispatch.py`、`control/engine_impl/dreaming_registry.py`、`control/jobs_impl/candidate_resolver.py`、`control/jobs_impl/evolve_job.py`、`control/scheduler.py` + `scheduler_impl/async_timer_scheduler.py`、`jiuwen_memory_entry/`（handler / server / http / mcp）、`deploy/config/`、`docs/specs/S02-memory-api.md`、`docs/specs/S03-control.md`、`docs/specs/S07-common.md` |
| 测试基线 | `pytest tests/unit -m unit`：5883 通过、7 跳过；相关 Python 文件 `ruff check` 0 error。分文件基线见「验证」 |
| Refs | — |

## 背景

**需求**：闲时对记忆定期做演进（consolidate / forget / 未来模式），作为
定时任务长期运行。设计要求：任意新演进模式 × 定期调度零额外调度代码；
不同 scope 独立配置；不重启即可开关调频；重启自动恢复。

**判别式**：演进流程有无"evolve 调用周围的特殊逻辑"——无则复用
EvolveJob（dreaming 命中）；有（切批 / 归档 / 批级失败隔离）则新建专用
Job 类（middle 命中，`MiddleToLongJob`）。

**分层定位**（自上而下）：

```
API 层      evolve 三态分发 + 鉴权（入口 / 每 tick / fan-out 逐桶）+ DreamingCoordinator
调度层      schedule_key 去重 / interval 定时 / supports_recurring 能力声明
候选层      统一 resolve()：四源一个接口、一个产出、一个调用点
演进层      mode 分支 + 算子插件；算法内部可自由查向量库 / ES
```

## 决策

### 用户画像的文档位置

画像生成只在文档模式下启用。缺少文档数据面或增量索引能力时，API 返回不支持原因。
Swarm Work 和 Code 的普通文档 SDK Provider 复用文档目录的共享 Runtime。启用周期
Dreaming 的 Provider 初始化时用本次可信身份恢复已有注册并登记个人任务。自动登记的
范围为当前用户。共享项目和团队由可信宿主单独绑定并提交。同一目录的会话共用调度器，
关闭 Dreaming 的会话不会借共享服务登记任务。SDK 装配后台任务时绑定该目录的忙闲判断。
同一用户的并发记忆操作全部结束后才就绪，其他用户独立计数。后台服务晚于会话启动时也沿用已有计数。
最后一个使用该 Runtime 的 Provider 关闭时，调度器随 Runtime 关闭，注册保留供下次恢复。
单次执行和定时执行共用 EvolveJob。`MEMORY_CONSOLIDATE` 使用同一个执行入口处理个人、项目与团队的普通长期条目。群体任务使用宿主绑定的项目和团队，Agent 任务使用当前 Agent。任务先复核成员或 Agent 身份，分别消费进度并限定实际文档或共享目标。EvolveJob 执行 API 绑定的巩固操作，先整理短事实，再为支持画像的文档模式个人任务生成画像并返回 `profile_path`。默认索引只返回条目变更。

文档模式的默认摘要任务在每个目标的 `MEMORY.md` 旁生成 `memory_summary.md`，并在
`summary_paths` 回显路径。个人画像以 `org/space/user` 固定范围，授权后可跨项目、团队、Agent 和会话选材。群体长期记忆沿用[群体记忆的归属规则](../control/F12-collective-memory.md)。项目事实随项目，团队约定跨项目复用，专家经验随专家跨团队复用。每个项目、团队和 Agent 各自巩固并汇总本目录的可读记忆。Team 会话分别预读当前项目和团队的摘要。
本人手动或定时整理文档时，按成员名册为仍在籍的同账号项目和团队各生成一份 `memory_summary.md`，与对应的 `MEMORY.md` 同级。复用本轮已整理的事实，不重复去重。涉及其他用户的名册不由个人任务代写，群体日记仍需可信群体上下文。根摘要只汇总根目录的长期记忆和日记，偏好和其他目录的内容不再额外汇总到根目录。
Portal 在任务进行中展示进度，结束后分别展示参与巩固的条目数和已提交的变更。

摘要纳入日记，沿用有效性、归档及专用记忆的保护条件，按模型上下文计算输入预算，直接生成 Markdown 自由正文。全部材料能放下时只调用一次，超出时并行生成分批摘要再综合，避免固定条数分批反复重写完整草稿。个人侧重持续事项与协作条件，项目侧重决策与边界，团队侧重共同约定与交接。综合段落无法逐字反推来源，因此非空摘要绑定全部输入，任一来源失效后需重新生成。
候选快照和提示词均未变化时复用上一次结果。个人和项目摘要只有新增材料时，若模型最终返回 `NO_MEMORY`，保留已核验的旧正文并更新来源记录，避免下一轮重复处理。全量重建时不沿用旧正文。空响应和截断内容不能发布。重试耗尽后保留原文件，本轮报告失败。共享文件发布前复核授权和成员范围。摘要使用现有整份 Markdown 条件发布，不参加普通条目索引。
Swarm 的进程内和 HTTP Provider 使用同一个整文档读取契约，按既有项目键或可信团队绑定并行预读已生成的摘要。读取时复核来源和条目权限，缺失或不可用时跳过该段。
本地 Swarm 的普通会话 Hook 与 SDK、HTTP 共用场景召回和 Dreaming 文档组装。Work 读取 `USER.md`，按场景原有范围检索，无可用结果时用当前项目的 `MEMORY.md` 兜底。本地模式的文档读取和编辑工具省略 project 时均使用安装项目的 `MEMORY.md`，显式空项目仍指向根文档。Work 会话预读 Dreaming 用户画像。无项目时同时读取 `memory/memory_summary.md`，有项目时读取对应的项目摘要。Team 根据可信绑定分别读项目和团队摘要，不预读专家摘要。画像和长期摘要各有并发上限和读取时限，某一段缺失或读取失败时保留其他召回内容。

Portal 在记忆列表显示当前整理状态、最近一次完成的结果和手动入口。忙时跳过与成功完成
分别展示。运行状态来自调度器，服务重启后重新积累。条目详情使用随成功提交写入的
`dreaming_history`，每条记忆保留最近 32 个自动整理事件。时间是实际写回时间，纠正
另外显示生效时间。Portal 用现有记录读取接口打开关联条目，按当前权限重新判定。
长期摘要由摘要模块生成，发布前比较此前的摘要快照并复核参与生成的记忆仍有效、内容仍一致。
个人和项目摘要复用已有来源清单与缓存指纹，仍扫描当前授权材料。缓存指纹、正文和来源清单均有效且输入未变时跳过模型。能确认归属但来源清单损坏时，即使指纹一致也重新生成。没有可验证的归属标记时（例如影子元数据丢失或手工修改过正文），保留文件，不读取或自动覆盖。仅新增时先核对旧来源的完整 Scope、ID、内容版本和提示词，再将旧正文与新增材料一起交给模型。修改、删除、合并导致旧来源变化，或有归属标记但旧来源无法验证时，使用当前可见材料重建。团队与 Agent 摘要沿用原逻辑。无需新增游标或迁移旧文件。
长期摘要按完整 Scope 一次读取所有来源。文档存储使用同一次 SQLite 查询的结果，避免两次偏移读取间等量删增导致有效条目遗漏。模型输入仍按上下文预算分批，发布前仍复核已选来源。回归测试覆盖首批中删除一条未入选的记忆并在末尾新增一条时，第 513 条有效记忆仍参与摘要。摘要扫描遇到存储错误、无法解码的记录或返回条数与总数不符时，停止该目标的摘要更新，保留已发布版本。完整读取后若有效材料已删空，清除旧摘要事实，仅保留无内容提示。若存储本身已丢失记录且正常返回空集，系统无法据此区分物理丢失与主动删除。
来源、授权范围和版本校验信息写入已有的文档影子库。摘要正文直接可读，旧版摘要仍可读，并在
下一次成功生成后切换格式。默认个人画像依次保留“人物档案”“个人偏好与协作方式”
“当前阶段与长期目标”“工作背景与常用环境”四个二级标题。缺少有效信息时省略对应章节及标题。
画像模型可在 Markdown 末行附加 keywords 注释，最多六个词。格式异常时丢弃标签，并保留同一行的可见正文。判断章节是否为空时忽略标签注释。手工改写正文后标签待下一次模型更新时重新提炼。四章内按主题写自然段，用具体场景说明用户的选择和下次协作方式。旧版列表画像即使没有新增材料，也可在画像整理时尝试重排。重排输出无效时保留旧画像和游标，整理轮次可以继续。

- 增量复用文档影子索引的提交序号。现有基线已能识别同 ID 正文编辑，补充状态、有效期和类别变化。条目巩固按任务目标和来源 Scope 保存游标，新增会话或成员只补读新来源。有效期到达开始或结束时，影子索引在下一次增量读取时补发变更序号，无需编辑正文。显式选材保留默认进度。
- 个人手动或定时巩固复核本人及目标空间权限后，可以巩固本人范围内的未共享项目和团队条目。共享日记继续要求可信群体上下文。首次使用此权限的个人文档任务以单独游标按页重扫历史，复用已有簇，群体任务和派生摘要预读继续沿用既有权限规则。
- 文档影子索引保存持久簇。个人以所有者为范围，项目和团队以各自的实际文档为范围。簇只存条目引用、向量和分区，首次借助独立游标分批纳入旧短事实，每批至多 32 条候选。后续只有变更条目重新判断归属。失效、归档、硬删除或正文已变化的成员不参与旧簇候选，编辑后可加入另一簇。显式选材可更新成员，保留默认游标。
- 按实际归属、共享标记和日记日期分区，把变更条目与簇中心比较。个人根目录的 USER.md 和 memory/MEMORY.md 可共同选取候选。簇中心由本次可读且有效的当前成员向量归一化后求平均，精确命中任一有效成员时优先使用该簇。初始余弦阈值为 0.72，正文相同直接命中，匹配不足时独立成簇。优先使用影子索引的向量模型，未配置模型时使用基于现有分词器的哈希向量。只读取本批分区的成员。首次运行时，本批第一条可建立初始簇，后续条目立即参与中心计算。候选选择发生在整批归簇之后，因此同批的新条目可以互相巩固。同簇候选先匹配相同正文，再按向量相似度排序，每条变更最多比较 10 个候选，模型按已保存的簇分批，每次调用最多送审同簇十对。同一条变更的候选一次送完，同簇多条变更的候选总数放得下时可合批。优先合批包含同一旧事实的候选组，旧正文在一次请求中只传一份。正文确定重复且满足规则时直接补来源。写回逐对复核，同组本身不表示等价。互补只拼接原文，保留条件和数字，生效起点不一致时暂缓。
- 跨会话重复表述可能来自不同 Agent、不同来源和不同时间。普通记忆比较时不要求 tier、memory_class、来源 Agent、会话、source_ref、user_metadata 和事件时间相同。独立 Agent 归属仍隔离。日记仅在同一归属的同一天内部比较，避免损失当天记录。分区变更后使用 clusters-v3 独立的簇和巩固进度，原画像游标不变。KV 巩固开始前继续补跑同一目标的 v2 索引修复记录。缺失事件时间且来源不同的同文事件交模型判断。精确正文相同时，同类别候选优先进入有上限的判重列表。
- 正文相同时，任一方是情景记忆且事件时间不同（含仅一方缺失）仍送模型判定。不同时间反复表达同一长期偏好可直接去重。模型看到类型和时间信息，无法排除独立事件时保留双方。写回要求记忆类别和有效期终点相同，归档不得丢失业务标注，纠正要求标注一致。跨类别仅比较，不自动修改彼此的原始文档。
- 批量判定、长期摘要、画像合并、经验合并判定和技能归纳共用 `globals.consolidation_max_tokens`。整理额度和显式模型输出额度都未设置时默认使用 16384 token。单独设置任一项时采用该值，同时设置取较小值，并受已知端点上限和上下文窗口约束。
- Swarm 单机模板会把 4096 传给普通模型请求。若直接用于整理，推理过程可能耗尽输出预算。内置装配和 Swarm 专属本机服务按配置来源区分普通默认值和模型限制，不依据数值猜测。全局 `llm_max_tokens` 继续用于普通请求，显式的 `llm.<实例>.params.llm_max_tokens` 仍限制整理。独立部署保留全局限制。通过模型 SDK 请求参数核对三阶段在普通默认值 4096 下请求 16384，已知端点上限 4096 时请求 4096。
- 复用构建层的两次尝试预算。若首次请求明确因输出额度过高被拒，按服务端声明的正整数上限重试一次，未给出时尝试 8192。只有能降低额度时才重发，不修改全局配置。无法识别的参数错误、鉴权错误、上下文溢出和超时直接报告。没有可校验的决策时不改写该批证据，任务失败后由下一轮继续读取未推进的增量。
- 项目或团队按实际文档过滤增量，再截取本轮批次。条目移出文档时同步剔除旧簇成员。相同目标的任务在读取游标前获取独占写锁，并在短事实写回前校验成员快照版本。所有目标条目巩固成功后即在锁内推进条目游标，释放锁后生成文档。文档失败不会让下轮重复判断已处理过的旧候选。下轮依据摘要输入指纹与画像游标独立重试，已发布且输入未变的摘要直接复用。巩固改写正文后，该条目通过新的增量序号重新归组。换向量模型后的历史重新建簇、跨簇关系的补召回和聚类效果标定，留待后续评估。
- 写回前重核条目权限，并在文档写窗口内比较两条记录与 Markdown 块。双方保持原 ID 和落点。相同或互补的冗余记录可归档，默认检索跳过，Markdown 移除冗余块，索引保留归档记录供回溯。明确纠正可复用同 Scope 已入库的新版本，旧块按现有替代语义移除。待修改或移除的 Markdown 块无法唯一定位时暂缓该对，实际写块失败时回滚对应写入。
- 群体长期文档保留来源坐标，按落点及共享标记分区。例如同一团队在两个项目中重复确认的团队约定可以一起巩固，两个项目各自的发布计划仍分开处理。项目日记按来源坐标和文档日期分别巩固。只从授权来源读取同簇候选。已授权的跨会话同义去重保留完整源身份。暂留跨物理 Scope 自动接替和删除后的画像证据回溯。全部 memory_class 和除 ARCHIVAL 外的 tier 都可进入选材，候选仍须满足中期、凭据、受保护条目、经验、技能、Schema 属性、挂树条目和接续记录等既有保护条件。

默认索引支持 AgentEngine、CloudEngine 和 InMemoryEngine。装配按 KV 的原子批量比较更新能力
决定是否可用，内存、SQLite、Postgres、单节点客户端 Redis 和提供该能力的加密封装使用同一条链路。
`CompositeDomainStore` 复用既有授权及 KV 访问，扫描授权 Scope 的条目，以内容版本及当前
有效性识别变更，每轮最多送入 32 条。簇和已读标记保存在实际 KV 的巩固命名空间。两条记忆
与索引修复记录一起条件提交。检索投影仍走 IndexBuilder，失败后下一轮先按已提交条目修复索引。
KV 聚类向量由 EmbedderProducer 装配，可通过 `globals.memory_consolidation.embedder` 指定具名实例。
默认复用 `embedder.default`，无该实例时走 Producer 的本地哈希实现。
默认索引的共享目标复用成员名册，按可信项目或团队绑定、活动成员范围和明确共享标记选材。
分片 KV 尚无贯穿多个物理后端的原子比较更新能力。

画像函数对来源分别鉴权，更新同一用户的一份文档。省略候选源时消费默认增量窗口。失效或被接替的旧记忆仅作为复核既有画像的材料，去重归档不产生撤回提示。
普通非默认项目的日记和长期记忆参与画像增量整理。本人未共享的项目和团队条目复用个人巩固授权，群体日记仍排除，独立 Agent 记忆逐条校验。明确标记其他作者的材料不进入个人画像。模型按来源区分本人偏好、他人观点和团队约定。沿用原增量游标，不因扩大范围重扫历史。
画像模型沿用抽取器的 LLM 依赖配置，`globals.memory_consolidation.llm` 缺省共享
`llm.default`。要为画像单独选模型，可引用已配置的 LLM 实例名或提供内联组件配置。
画像合并通过可配置策略交付，默认提示词定义四个候选章节，只输出有正文的章节。Portal 连续展示并按整份 Markdown 保存画像。文档读取、校验及发布继续由画像编排负责。配置和接口见 S05。
显式指定候选源时，用所选条目发起巩固，并从其持久簇补充候选。画像重新读取所选条目与本次受影响的可读条目，保留两个默认游标。选空时跳过写入。

同一轮中，模型仍按簇组批。同簇内及跨簇只要批次不共享条目就可以并发。按完整 Scope 和 ID 判断依赖，保留直接和间接依赖的顺序。写回仍在调用线程按原有条件逐对复核。所有目标完成条目写回后再统一生成各目录摘要及个人画像，避免读取尚未合并的材料。阶段内最多同时执行三个内置模型调用。同一组任务及其嵌套批次共用最多三个工作线程。每个嵌套任务保留一个子批次在当前线程执行，其他子批次交给共享池。这样即使第一个父任务先启动，也不会占着一个线程等待另外两个线程执行它的全部子批次。父任务还可以接手排队中的子批次。测试强制首组两个调用启动后才提交下一组，验证三个调用能同时执行并按输入顺序返回。同步算子不反向依赖控制层异步执行器。去重、摘要和画像沿用构建层的统一重试入口，文本校验与模型调用共用一次重试预算。失败或取消时等待在途任务退出，已提交的结果仍可追踪。

摘要优先用模型提供的 token 计数器。无计数器时以 UTF-8 字节数保守估算，不依赖联网下载词表。摘要正文目标为 600 字，推理模型仍需额外生成空间，因此长期摘要在已知上下文窗口时最多预留一半输出。未知窗口时沿用原有输入分批大小，避免误把组批估值当成模型限制。模型声明上下文窗口时，批量判重按序列化消息扣除输入和封装占用，剩余空间不足一个 token 时不发送请求。画像合并沿用字符分批，模型声明窗口时还要给旧画像、当前证据和提示词留出空间。提示词要求每批合并后的画像全文控制在 5000 字以内，保留用户明确确认的要求及适用条件。除明确输出超限外，重试沿用本批次的输出额度。扣除提示词和消息封装后按序列化材料组批。单条超长时切分文本，最多综合八层，中间层单独成批的草稿原样带入下一层，下一层无法减少草稿数时停止并保留旧文档。对空响应、临时服务错误和无效摘要或判定结果，每批最多重试一次。超时和不可重试的服务错误沿用统一策略直接失败。阶段与每次调用均记录耗时，调用按任务、目标类型、批次、材料数、字符量、可用的 token 数、结束原因及错误类别追踪，不记录记忆正文。验证覆盖并发上限、取消后已发布结果、失败游标、预算分批及吞吐日志。实际模型耗时需在部署环境测量。

普通巩固与目录长期摘要经 Producer 独立选型，个人画像仍经原画像合并算子装配。
默认算法的候选与写回使用完整 Scope 和 ID，送模型时按批分配独立编号。每次条目提交和摘要
发布即时登记到当前任务结果。后续异常时回显已提交 ID 和摘要路径，任务保留失败状态并标记需要对账。
出站清单将内置巩固和摘要算子登记为本地编排，LLM 与 Embedder 保留各自的数据去向声明。
回归覆盖跨会话同 ID 的不同
事实与重复事实，以及条目提交、摘要发布和画像生成期间的取消。跨会话同 ID 的实际写回在 KV 路径验证。SQLite 文档影子索引当前要求整库 ID 唯一。

升级后，启用文档写入并配置根目录的常驻服务默认每四小时整理一次画像。设置 `globals.memory_consolidation.enabled: false` 可关闭自动登记；已有登记可通过 `evolve(..., dreaming=False)` 注销。保留显式配置的注册表，自动分配注册表时跳过已有的 KV 名。默认调度器为 `in_process` 时会切换到 `async_timer` 并记录日志，其他调度器保持用户的配置。常驻宿主经统一装配准备调度配置，调用 `evolve(scope, MEMORY_CONSOLIDATE, dreaming=True, reuse_existing=True)` 登记默认后台周期任务。相同周期复用已有任务。首次登记失败记录日志，后续请求可以重试。

个人版 Swarm 沿用现有的 `HttpServer.start()`。服务启动时恢复已有任务；新用户首次成功访问内置记忆或打开画像页面时，HTTP 服务按请求认证的用户自动登记画像任务，按配置周期运行。

独立 HTTP、MCP 与本机常驻服务共用周期登记。文档模式延续原有默认行为，默认索引模式通过
`globals.memory_consolidation.enabled=true` 启用自动登记。固定个人身份通过运行时认证后在
启动时登记，其他用户在首次通过认证并使用服务时按本人身份登记。只有代理身份时跳过。
跨重启恢复使用部署配置的持久注册表。Swarm 继续由文档 SDK Provider 初始化登记。
同一份 Dreaming 注册表沿用单实例锁。

摘要生成沿用 Portal 的本人校验。任务在演进返回后取消时，结果保留摘要路径与已写入的条目 ID，并标记是否需要核对输出后再重试。

默认本地单用户画像写到 SDK 文档根下的 `memory/dreaming/user_profile.md`，便于直接查看和编辑。固定路径只属于默认本地范围。其他范围通过各自的摘要子目录存放画像。

Portal 的「更新摘要」按需运行一次增量画像巩固，完成后重新读取正文。每批自动生成
都要产出有效 Markdown 正文；任一批校验失败时保留发布前的画像与增量游标。

Portal、进程内 SDK 和 HTTP 预读统一用 `read_md_file(whole_document=True)` 读取画像全文和修订版本。Portal 保存使用 `edit_md_file(revision=...)`，保留后台增量游标。普通进程内 SDK 和 HTTP 的回答预读使用现有 Provider 入口。它们经本人授权读取已生成的画像正文，在原有 USER.md 与相关记忆之后附加独立小节，最多 2000 字符；画像为空、不可用或读取失败时保留原有预读结果。预读期间不生成画像，也不增加相关记忆搜索。接续模式沿用原有预读。HTTP 画像读取失败不计入普通记忆熔断。画像巩固的自动增量和显式选材均排除带凭据标记的记忆。

早期试用写出的画像在下一次读取时迁移，文件内的手工编辑和输入游标一起保留。验证覆盖旧文件迁移、迁移后继续增量整合，以及看门狗跳过新旧路径。

整合结果面向用户本人，沿用上文定义的四章次序，并在 Portal 按章节查看和编辑。优先呈现用户明确表达的事实、偏好和纠正。旧游标格式在下一次默认摘要重扫扩展后的来源。增量整合保留仍有效的用户编辑，按已有证据记录项目、任务或时间范围，区分方案、决定和验证结果。已有摘要符合四章结构及段落要求且没有实质变化时，提示模型原样返回。即使没有新增证据，默认策略也会重排仍使用旧章节结构的画像，继续保留手工内容和原有增量游标。

### D1：dreaming 是调度标志，不是演进模式（与 mode 正交）

不设 `EvolveMode.DREAMING`。mode 决定"对记忆做什么"，dreaming 决定
"要不要定期跑"——任意 mode × 定期调度免费组合，新增 mode 零调度层改动。
没有全局模式开关：任务存不存在完全由注册表决定，开 = 注册一条，
关 = 注销一条。

### D2：evolve 三态语义（注册键 = scope 五元组 + mode）

| `dreaming` | 语义 | 未命中注册表时 |
|---|---|---|
| `None` | 立即跑（一次性 EvolveJob，返回 job_id） | —（不查注册表） |
| `True` | 注册定时（`interval` 必填 >0；同 key 已存在 = 换绑新 Job，即改参数） | —（覆写同 key） |
| `False` | 注销：持久化 `CANCEL_REQUESTED` → `scheduler.cancel` → 删除注册项 | **静默返回 None（幂等）** |

注销必须带 mode（注册键含 mode）；未命中注销不退化为立即跑，不抛
NotFoundError。scope 是精确五元组匹配，与存储层隔离语义一致——注册到哪个
桶就只处理哪个桶。

### D3：候选源四型（数据，不是代码）

```python
PredicateCandidate(filters, window)   # ① 谓词源：list_units + filters 下推，恒单桶
IdsCandidate(unit_ids)                # ② 点名源：load_units 点读，差集回显
RecallCandidate(query, channels, top_k, filters)  # ③ 召回源：Retriever 全链路，每 tick 重召回
FanOutCandidate(child, require_empty, require_nonempty)  # ④ 枚举源：scopes() 枚举子桶 × ①，多桶
```

- **统一接口**：`CandidateResolver.resolve() -> CandidateOutcome(groups=[CandidateGroup(scope, units)])`；
  EvolveJob 只调这一个方法，不感知源类型。①②③恒单桶、④多桶，演进统一
  逐桶进行（consolidate 需桶内上下文，不跨用户混桶）。
- **四源 filters 契约**：①本体（选料即条件句）；②无（id 即完整答案，叠加
  条件 = 越权替用户筛）；③收窄用（query 管像什么，filters 管还须满足什么，
  与 search 接口同构）；④嵌套在 child（选桶靠 scopes 枚举 + 形状约束，
  桶内选料委托①）。
- **候选源必须是数据不是代码**（JSON 可序列化 → 进注册表 → 持久化 →
  重启可恢复）。dict DSL 形态：`{"type": "predicate", "window": 3600}`。
- **注册前 canonical 校验**：dict 与 Python dataclass 都经 `to_dict → from_dict`
  round-trip；`window/top_k/unit_ids` 等值域统一校验。`fan_out.child` 只允许
  predicate，显式传其他 type 必须拒绝，禁止静默扩大为全量选批。
- **②点名源遇缺 id**：照常演进 + 差集回显（`requested_ids` / `loaded_ids` /
  `skipped`）——不静默漏、不炸整批，与检索侧 UnitReader"底层不裁决，
  结果可追责"同构。
- **③每 tick 重新召回**（刻意）：top-k 是"当前时刻"的答案，语义随时间
  漂移，不适合增量语义。
- **fan-out 覆盖判定**（`covered_by`）：父 scope 非空字段 = 前缀约束；
  `require_empty` / `require_nonempty` 对子桶 scope 字段施形状约束（如
  "所有用户桶" = `require_empty={"agent","session"}`）——只收窄不放大，
  无越权面。桶集合来自 Engine 候选数据面的 `candidate_scopes()`：
  InMemoryEngine 走 KVStore，CloudEngine 走 DomainStore，避免正常查询与 dreaming
  看到两份不同数据。
- **链条归属**：EvolveJob 拥有链条（候选 → middle 排除 → 演进 → 回显），
  Engine 只做装配与分发（candidate→resolver 翻译），Scheduler 拥有调度。
  立即跑与定时跑共用同一个 `EvolveJob.run()`；红线：立即跑必须经
  EvolveJob 提交，不得另写第二份链条。
- **容量边界**：单桶和整个 fan-out 每轮均最多 10000 条候选，
  fan-out 最多 1000 个桶；`IdsCandidate.unit_ids` 和
  `RecallCandidate.top_k` 均上限 10000。超限 `ValidationError`，调用方须用
  scope / filters / window 收窄。

### D4：候选源双注册表（kind 判别键单源）

| 注册表 | 位置 | 用途 |
|---|---|---|
| `_CANDIDATE_CODECS` | `common/type_def/candidate.py` | 序列化（dict DSL ↔ dataclass） |
| `_RESOLVER_FACTORIES` | `control/engine_impl/evolve_dispatch.py` | 装配（candidate → resolver） |

每型 dataclass 持 `kind: ClassVar[str]`（与 dict DSL 的 `type` 值同源），
两侧分派不可能漂移。重复 / 空 kind → `ValidationError`；未注册 kind 统一
`ValidationError`（鉴权前拦截）。新增候选源 = 新 dataclass + 两表各一条，
零分支表改动（isinstance 阶梯已移除）。

### D5：时间窗轴 t_ingest + filters 下推

时间窗轴用 `t_ingest`（摄入时间，恒非空——内核强制盖章），不用
`t_message`（调用方可传空，`gte` 下静默排外）。`window` 每 tick 现算
`FilterClause("t_ingest", GTE, cutoff_ms)` 与静态 filters AND 合并后经
`list_units(filters=...)` 下推（cutoff 不落盘——注册时算死会让窗口起点
冻结）。t_ingest 已入 `_BUILTIN_FIELDS` 白名单（2026-09-15）。

缺省**不**注入 `lifecycle=active` 静态子句：`candidate=None` 是谓词全量
源（现状行为等价物）；forget 等模式恰需处理终态记忆，要 active-only
由调用方显式传 filters。

### D6：调度层——schedule_key 去重 + supports_recurring fail-fast

- `Job.schedule_key` 属性（默认任务类名）：`EvolveJob` 覆写为 scope 五元组
  + `"evolve"` + mode；驱动 Job 前缀 `dreaming:`，一次性 Job 前缀
  `evolve:`。Scheduler 去重 / skip-tick / cancel 只依赖该键，零业务知识。
- `Scheduler.supports_recurring` 能力声明（默认 False，fail closed）：
  dreaming 注册前校验，不支持 → `ValidationError`（"注册了定时但只同步
  跑一次"的静默降级当场暴露）。生产部署默认调度器 `async_timer`。

### D7：持续授权 + PEP 边界（鉴权整体上移 API 层）

- **注册表 `DreamingEntry` 记录 `created_by`**（注册者 actor，可持久化）。
  PR2 接线在该服务端字段附带私有安全快照，保存原角色、到期时间、凭据指纹/issuer/
  复核能力、委托 ID 和可信环境；不保存 token，不将 actor-only 记录解释为认证结果。
  编解码归 API 层，Control 只透传数据，不依赖安全类型或承担鉴权。
- **每 tick 复验**：驱动 Job 以注册者身份复验（与入口同一套 `_authorize`
  组件，判定不漂移）；`PermissionDeniedError` → 注销注册表 + 父定时器
  终态 FAILED（`stopped_reason=permission_denied`，防重启复活）。
- **恢复即复验**：重启恢复逐条以 created_by 复验，失效任务不复活。
- **fan-out 逐桶裁决**（`DreamingCoordinator.authorize_fan_out`）：每轮
  枚举命中桶 → 逐桶鉴权 + 空间可写校验 → 获准桶才提交；拒绝桶标签经
  `denied_scopes` 仅以 `count:N` 脱敏摘要随 JobInfo 回显（不静默吞、不中断
  其余桶，也不泄露无权资源名）。每轮重新裁决，权限变化即时生效。
- **架构归属**：`DreamingCoordinator` + `DreamingDriverJob` 在 API 层
  （`api/memory_api_impl/dreaming.py`）；Control 层纯执行（Engine.evolve
  只剩立即执行链，收 API 层裁决产物 `buckets` / `denied_scopes` 透传；
  FanOutResolver 收已裁决获准桶列表，`buckets=None` = 内核直调路径
  自行枚举、无授权语义）。驱动 Job 不执行演进——每 tick = 复验 →
  fan-out 裁决 → 经 `commands.evolve` 派生一次性 EvolveJob（唯一执行
  链条，`JobInfo.detail.spawned_job_id` 回显派生关系）。

### D8：单实例与主备部署

1. **注册写序**：submit → `registry.save`；save 失败回滚 `cancel`（register
   抛错前 cancel 已提交 Job 再上抛；restore 换绑失败 cancel 新 Job +
   warning 跳过、entry 保留旧值下次重启可恢复）——不留"定时器在跑、
   注册表无记录"的幽灵任务。每次注册递增 `generation`，已经排队的旧代
   Driver 即使复用了同一 schedule_key/job_id，也不能执行或删除新声明。
2. **注销状态机**：`ACTIVE → CANCEL_REQUESTED → CANCELLED/删除`。注销先
   持久化期望状态，再释放协调器状态锁并等待 Scheduler；取消失败保留
   `CANCEL_REQUESTED`，Driver 在 tick 开头及提交一次性 EvolveJob 前复核
   `state + generation + job_id` 并自停，重启恢复只收口、不复活。Scheduler
   的阻塞调用不得发生在协调器状态锁内；生命周期操作由独立串行锁保序，
   tick 清理只拿短状态锁，避免 cancel 与授权失败清理互等。
3. **leader 锁**：支持周期任务的长命实例启动时即使注册表为空也参与竞选，
   register 前复核领导权。优先使用显式注入的 `LockProvider`。无显式锁时，固定路径
   SQLite 注册表复用 `claim_single_writer("dreaming")`，和接续任务使用不同的命名空间。
   正常关闭由持有者释放，进程被强杀时由操作系统释放，无需续租或删除锁文件。
   **升级或回滚时先停原进程**。接管前若发现旧版 `dreaming_instance_lock` 租约仍
   有效，新版告警并按租约竞争处理。租约释放或过期后只取文件锁，不改写旧记录。
   旧版不能识别文件锁，因此不同锁协议的进程不能并行使用同一个 SQLite 注册表。
   其他不支持固定单写声明的 KV 继续使用 owner+TTL 兜底。
   LockProvider 和 KV 租约都按 lease/3 自动续租。每个 tick 执行前再次
   复核。续租失败回调取消本实例全部 driver；tick 复核失锁时父任务以
   `stopped_reason=leadership_lost` 失败停摆。失锁时停止后续执行步骤，
   已进入的同步 Evolver 调用不强制中断。
   `assembly` 在存在 `lock.dreaming` 时把该独立具名实例注入注册表；local/online
   Docker profile 已与 Redis KV 同地址显式装配 Redis lock，不静默使用进程锁。
   LockProvider 租约不由 registry 覆盖，使用 provider 配置的
   `lease_ms`（默认 30 秒）。注册、注销、恢复由生命周期操作锁串行；失锁清理
   只拿短状态锁并在锁外取消，避免阻塞 Scheduler。register/unregister 均要求
   当前实例仍是 leader，非 leader 只报错，不删
   共享注册表。恢复幂等缓存只在当前 leader 任期内有效；失锁或主动
   放锁后清空，下次获锁必须重扫。恢复逐条在 submit 后和 registry.save 后
   复验持锁状态，中途失锁取消本地驱动并立即中止，不继续处理后续记录。
4. **恢复与错误隔离**：单实例启动遇到文件锁冲突时立即拒绝，禁止退回 KV 抢占。
   租约可能由已退出的实例遗留，启动进程每秒重试获取一次，按单调时钟等待一个租期
   加 5 秒（默认 35 秒）。在此期间不重复提交任务，停止请求可中断等待。
   租约竞争超时报告 `RuntimeError`，后端故障直接上报。日常注册与注销不做启动重试。
   默认 in_process 且空表仍可 no-op；周期调度器即使空表也持 leader 锁。持锁后
   重新扫描注册表，逐条复验注册身份和任务配置。主备模式下，启动恢复遇到后端故障
   会报错，运行期间的竞选或恢复故障记录错误并重试。
5. **长命 surface 钩子**：`Server.restore_dreaming()`（`jiuwen_memory_entry/core/server.py`）
   经 `getattr` 探测（不属于 MemoryAPI 公共契约——任意主体可触发的恢复
   会把部署模型决定权让渡给调用方）；HTTP / MCP server 启动时调用，
   短命进程（CLI）不得调用。
6. **批次标记归属**：dreaming 批次标记若被系统行为依赖，必须落
   `system_metadata.*`；`user_metadata` 只放用户业务标注。
7. **主备模式**：设置 `globals.dreaming_standby: true`。所有实例须使用支持周期任务的
   调度器、同一份持久化任务注册表和同一把共享分布式锁，内置实现使用独立的
   `lock.dreaming` Redis 实例配置。确认锁竞争时，备实例继续对外服务，每两秒重试。
   抢到锁后重扫并换绑任务，恢复完成后才接受周期注册与注销。备实例上的这两类请求返回
   HTTP 503，可由调用方在主实例重试。失锁后取消本机 driver 并重新参与竞选。
   续租等待受本地租约截止时间约束，后端无响应时到期停止本机调度。
   定时任务注册表在常驻锁看守循环上保留连接池，竞选、续租和释放复用该池，停机时在原循环关闭连接。
   主备要求任务 KV 支持原子条件更新和删除。登记、换绑、注销和到期时间回写
   都比较调用方先前读取的注册值，已被其他实例更新的记录保留。
   Runtime 关闭先停止并等待竞选，再等待任务收尾，最后释放租约。
   分区或进程停顿可能使租约在正在执行的同步写入完成前失效，此模式没有写入 fencing。

### D9：JobInfo 回显语义

- `mode` 回落源统一 `job.mode or type(job).__name__`（五处路径一致，
  鉴权点对同一任务看到同一 mode）。
- 授权拒绝：父定时器终态 FAILED；退出路径只把 RUNNING → SUCCEEDED
  （FAILED / CANCELLED 不覆写）。
- 同 schedule_key 窗口内复活（重新注册走刷新路径）时清理上一生命周期的
  `stopped_reason` / `finished_at` 残留。
- 更新现有 schedule_key 时若 registry.save 失败，恢复旧 Job 声明；只有首次
  新建失败才 cancel，避免复用 job_id 时误杀原健康任务。
- Scheduler 的 cancel/status 在运行期由私有循环串行化，停止后查询只读历史；
  shutdown 取消 Timer/排队任务，通知在飞任务协作式收尾，等待 drain 后回收循环与线程。
  正常完成的任务保留 SUCCEEDED，响应取消提前结束的任务为 CANCELLED。父周期任务汇总最近运行状态；一次性
  任务与已终止父周期任务共用有界 JobInfo 历史，最多保留 10000 条。
- 同步 Evolver 返回后先合并 `created_ids/updated_ids/superseded_ids/forgotten_ids`
  再响应取消。若写入后收到取消，JobInfo 为 `CANCELLED`，同时回显
  `partial_write=true`、`completed_groups` 与结果 ID，并标记
  `retry_requires_reconciliation=true`；调用方须先按 ID 核对真源，不能盲重试。
- 注册表单条损坏记录（坏 JSON / 缺字段）：`load_all()` 逐条容错
  warning + 跳过，保留在 KV（装配修复后下次重启可恢复），不拖垮健康任务。
- 注册键使用 scope 五元组 + mode 的规范 JSON/Base64URL 编码，不再依赖
  `/` / `:` 分隔；兼容读旧键并在后续 save 时迁移。
- 空间已归档/冻结/删除等持久不可写状态以
  `stopped_reason=space_not_writable` 停止父周期任务并移除声明，
  不在后续 tick 无限失败重试。

## 入口接线

HTTP 与 CLI 经 `api_contract` 从 `MemoryAPI.evolve` 签名机械派生契约
（`--dreaming` / `--interval` / `--candidate` 自动生成，畸形类型在
`parse_request` 边界 400）；MCP 走共享 dispatch（`handler.py::_evolve`），
`memory_evolve` 工具签名暴露三参数。注册时的认证身份写进台账
`created_by`，成为每轮 tick 复验授权的锚点。

## 扩展指南

### 经验整理任务与周期恢复

`experience_consolidate` 是演进 mode，`dreaming=True` 仍只负责周期调度。
同一轮先按 filter 取经验，再由配置好的实例执行 Curator → Abstractor → 落盘；
专用 mode 不按条目 profile 分组，整理失败本轮不归纳，后续周期重试。
普通 mode 未配置显式绑定时保留原有执行路径。

`engine.params.mode_evolvers` 支持短值具名 Evolver 引用，或长值
`{evolver: experience, domain_store: experience, retriever: experience}`。
显式数据面用于本轮候选取数，不改变公共 get/list/update/delete。fan-out 鉴权枚举
经 `candidate_scopes_for_mode(mode)` 读取同一真源；recall 候选在切换真源时必须
同时绑定 Retriever，避免用普通索引召回 ID 后到经验真源点读。配置错误在注册/恢复
前经 `validate_evolve_mode` 预检，执行入口也重复核对；不等到首次周期 tick 才报错。

首次注册就保存 `next_due_at`，成功提交一次性演进后同时回写 `last_triggered`
和下一次到期时间。重启按剩余秒数计算 `first_delay`，已过期为 0，覆盖首次执行
前反复重启；重复注册沿用起算点，修改 interval 时保留已经等待的时间。

Swarm 的 SDK 宿主首次注册经验整理即指定 8 小时间隔，并提供前台运行状态检查。到期仍忙时，
保留该次到期时间，等空闲后提交一次演进。恢复时先装配运行状态检查，已保存的同间隔计划
保留到期时间，其他间隔更新为宿主指定值。运行状态回调由宿主启动时提供，持久化注册表保存时间和调度数据。
旧记录优先从 `last_triggered + interval` 推导；无任何历史锚点时首次恢复补齐
到期时间并保存。该回退无法还原旧版本没有记录的历史等待时长。
generation 校验、领导租约、提交后保存与失败回滚顺序不变。

仅保存 `last_triggered` 的方案无法覆盖第一次执行前重启，因此不采用；也不通过
修改 Scheduler 的业务分支实现经验算法，或在文档 list 中拼接全部 KV 来补候选。

验证包含 `test_mode_evolvers.py`、`test_dreaming_coordinator.py` 与 provider 的真实
装配回归：专用数据面 fan-out/recall、缺绑定预检、首次到期跨多次重启、旧记录迁移、
skill=false 仅整理，以及普通文档列举不混入经验 KV。

**新增演进 mode**（复用调度/注册表/持久化/恢复）：

| 步 | 改动 |
|---|---|
| 1 | `EvolveMode` 枚举加值（`construction/evolver.py`） |
| 2 | Evolver 加分支方法（主体工作量） |
| 3 | 若需专用处理实例，配置 `engine.params.mode_evolvers` 显式绑定 Evolver；候选真源不同则同时声明 `domain_store`，recall 源还需绑定同源 `retriever` |
| 4 | 调 `evolve(scope, mode, dreaming=true, interval=N)` 注册 |

**新增候选源类型**（四条，零分支表改动）：新 dataclass（含 `kind: ClassVar[str]`
+ `__post_init__` 校验）+ `_CANDIDATE_CODECS` 一条 codec + 新 Resolver 类 +
`_RESOLVER_FACTORIES` 一条工厂。

**场景速查**：

| 场景 | 操作 |
|---|---|
| 用户桶定期演进 | `scope={org, user}, dreaming=true, interval=N` |
| 公司级共享桶 | `scope={org}`（独立桶，非聚合） |
| 团队里只演进某人写的 | 上行 + filters `system_metadata.author_principal eq "user:bob"` |
| 全组织逐用户 | 候选源④ fan-out（一条注册，每 tick 枚举实际子桶，新用户自动覆盖） |
| 点名某几条 | 候选源②（id 列表会过期，即时语义为主） |
| 按主题语义选批 | 候选源③（query + filters 正交） |

## 拒绝的方案

| 拒绝 | 理由 |
|---|---|
| 按会话的项目和团队逐级嵌套长期文档 | 同一团队的约定会分散到多个项目，同一专家的经验也会随团队拆开。按落点平级存储可让写入去重、文档读取和巩固使用同一份记忆。 |
| admin 三键全局配置（v1 方案） | 全局单份，per-scope 需矩阵式键值；evolve 天然携带 scope/mode 两个注册维度 |
| write 接口做配置入口 | 单条记忆属性（高频、用户权限）vs 调度配置（低频、管理操作）——语义/时机/权限三重错配 |
| Python callable 过滤器 | 函数无法持久化到 KV（v1 栽过"存不进注册表"的坑）、全量拉取浪费；FilterExpr 是数据可序列化 |
| 新建 DreamingJob 专用类 | dreaming 无"evolve 周围的特殊逻辑"，复用 EvolveJob |
| `t_message` 时间轴 | 调用方可传空 → `gte` 静默排外；"新增记忆"语义对位 t_ingest |
| 缺省注入 lifecycle=active | forget 等模式恰需处理终态；缺省过滤替调用方裁决，破坏点名源契约 |
| 未命中注销抛 NotFoundError / 退化为立即跑 | 幂等注销是运维刚需（重启重放不应报错）；"取消订阅却寄了份报纸"写放大且语义不可预期 |
| 注册时一次性鉴权、之后永续 | 权限回收对长命定时任务失效——恰是最需复验的场景 |
| fan-out 整体鉴权（父 scope 一次过） | 子桶可能跨 space，父 scope 授权不代表子桶授权——逐桶是唯一正确粒度 |
| Scheduler 识别 (scope, mode) 业务键 | 业务知识下沉调度器，各实现漂移；通用键在 Job 契约声明一次 |
| 重启时直接删除租约，或在未获锁时跳过恢复 | 仍在运行的实例可能继续整理。直接删锁会造成重复执行，跳过恢复可能遗漏定时任务 |
| InProcessScheduler 加周期支持 / 注册静默降级一次性跑 | 同步实现起线程伪装异步掩盖装配错误；fail fast 优于静默降级 |
| 分布式调度器 / 无锁多实例 | 主备实例复用本地调度器，由共享租约协调任务接管 |
| control 层 EvolveGuard 端口 + 闭包（初版落地形态） | 破坏 PEP 边界（S03：鉴权在 API 层，control 不持有 identity）；control 开第二鉴权口，判定漂移只是时间问题 |
| API 层直接持有 EvolveJob 做持续授权 | 执行链捏在 API 层，破坏"演进必须经 EvolveJob 提交"红线 |
| 恢复路径绕过复验直接重提 | 重启即洗白——与 D7 恢复即复验矛盾 |
| candidate 插件化（Factory/Producer） | 候选源必须是数据不是代码；插件化引入"往注册表塞代码对象"通道 |
| 类对象作注册表键 | dict DSL 持久化侧仍需字符串键，两侧键不同源会漂移 |
| 单一全局注册表合并 codec 与 resolver | 分属 common（数据）与 control（装配），合并造成跨层反向依赖 |
| 点名源遇缺 id 报错 / 静默忽略 | 一条边缘状态不应炸整批；静默漏处理比失败更危险——差集回显 |
| 链条抽到 Engine._evolve_once（B 形态） | Job 保持自足执行单元，EvolveJobSpec/JobFactory/E-06 注入模式全不动，改动面最小 |

## 验证

- `tests/integration/portal/test_document_portal.py` 覆盖团队跨项目、专家跨团队的写入去重和读取，验证项目与团队分别发布摘要、专家只生成一份摘要，项目日记按日期隔离。
- 同一团队的两个成员跨项目提交相同约定时，去重后 Markdown 和 SDK 各呈现一份，保留的记忆可以编辑或删除。普通归档仍保留正文，不能仅凭归档状态跳过文档归属检查。
- 项目和团队长期摘要沿用正文的成员规则。退出成员的历史贡献仍可供同账号的在籍成员读取和刷新摘要，退出成员本人无权读取。成员资格变化时重新校验发布权限。
- dreaming / Scheduler / API 接入 / MCP 定向回归全绿；相关 Python
  文件 `ruff check` 0 error。
- `tests/unit/api/test_dreaming_coordinator.py`：注册 / 幂等注销 / tick
  复验拒绝停摆（FAILED 非 SUCCEEDED）/ fan-out 逐桶裁决 / 文件锁互斥与强杀后接管 /
  租约重试、超时与取消 / 损坏与无主 entry 容错 / 空表 no-op / 写序回滚（save 失败 →
  cancel + 异常上抛，register 与 restore 两路径）/ 注册 save 期间失锁串行化 /
  leader 任期切换后恢复缓存失效 / restore 换绑期间失锁中止 /
  三态分发真实装配。
- `tests/unit/control/test_dreaming_dispatch.py`：纯执行链 +
  candidate→resolver 注册表分派 + forget 链 + 注销态。
- `tests/unit/control/test_candidate_resolver.py`：四源 resolve 语义 +
  t_ingest 时间窗下推。
- `tests/unit/common/test_candidate.py`：kind 注册表、round-trip、校验。
- `tests/unit/control/test_async_timer_scheduler.py`：schedule_key 去重 /
  私有循环生命周期 / shutdown 收尾。
- `tests/unit/jiuwen_memory_entry/test_handler.py`：MCP dispatch 三态
  透传 + 畸形类型 400 拒绝。

## 已知遗留

- **同步写入 fencing 未实现**：协作式取消只能在执行边界检查；已进入的同步
  Evolver 仍可能完成写入。已返回的提交结果会随 CANCELLED 状态回显；底层
  若在抛错前写入且未返回 ID，调度层仍无法完整推断。严格跨实例零重叠需要
  存储边界原子 fencing 校验。

- **查询接口形态待定**：dreaming 注册表对外暴露（`dreaming_list` verb 或
  扩 job 查询 verb）——`DreamingRegistry.load_all()` 已就绪，只差暴露形态。
- **时间窗无补偿**：tick 延迟漏处理的记忆等下个窗口（可升级 KV 记
  last_success_ts）。
- **middle 排除仍在 Python 侧**：NE 对字段缺失的语义跨后端验证后可下推。
- **KV list 的 filters 未编译进 SQL**：`compile_pg_filter` 已就绪（纯后端
  改动即获真实收益）；pg/ES 编译器对 `t_ingest` 的回归用例未单独补
  （Python 求值器侧已由 resolver 单测覆盖）。存量索引投影无 `t_ingest`
  字段，真后端按它过滤时存量记录缺字段排外——dreaming 语义只关心新写入，
  影响可忽略。
- **两处注册表键集一致性靠测试断言**：新增类型漏注册一侧，键集断言需
  同提交更新方能暴露。
- **`restore_dreaming` 经 getattr 探测**：公共化需先定义"谁能触发恢复"
  的授权语义，暂缓。
- **KV 租约兜底不要求后端支持 CAS**：写后 owner 复核 + 每 tick 检查可检测所有权变化，
  检测失锁后通过取消信号停止后续执行步骤；严格跨进程原子竞选仍须注入 Redis LockProvider；KV 路径只作
  本地/单实例兜底。
- **部署边界**：本机文件锁要求实例使用同一固定路径。切换锁机制前应停掉旧实例，
  不支持使用不同锁机制的实例并发操作同一注册表。多机主备使用共享分布式锁。

## 2026-09-22：内部提交与取消传播修复

内部调度循环的 `submit` 必须 await 实际提交体，否则驱动拿到协程对象，
EvolveJob 没有入队。取消采用父定时器与实例/派生任务共享的线程安全信号：
排队驱动在消费前检查，EvolveJob 在解析前、每桶派发前和工作线程中检查。
当前同步调用允许结束，后续桶停止；同 scope 无关任务继续消费。

拒绝只删除 TimerEntry：这会遗漏已排队的工作。也不通过取消整条 drain 协程
实现注销，因为它会干扰同 scope 无关任务，且不能终止已进入的同步线程。
取消生命周期不复用到重新注册的任务；活跃声明更新仍保留现有归属。

验证使用 `tests/unit/api/test_dreaming_runtime.py` 的真实装配链，仅替换底层
Evolver：覆盖实际 tick 执行、排队驱动注销及重注册、排队演进注销/失锁、
fan-out 首桶执行期间注销/失锁，以及工作线程排队期间取消。
本次合入基线：dreaming runtime/coordinator、async timer、dispatch、
candidate/resolver、application ports、CloudEngine、handler 与 MCP 定向回归
全部通过；修改的 Python 文件通过 Ruff 检查。

## 接入配置：启用 LLM 抽取与归纳

默认离线装配不保证执行语义归纳：`extractor.default` 为 `dynamic_llm`，没有匹配 prompt 策略时回退 `legacy` keyword；`abstractor.default` 为 `concat`。仅配置 `llm.default` 不会自动切换这两个算子。需要固定使用 LLM 时，显式将二者设为 `target: llm`、`params: {llm: default}`，并配置可用的 `llm.default`。完整配置与验证步骤见 [SDK 部署](../../zh/安装指导/SDK部署.md#31-让抽取与归纳调用-llm)。任务成功不保证 `created_ids` 非空，仍需核对输入、去重与模型输出。本说明修复 #427 的接入文档缺口，不改变离线默认值或抽取策略。
