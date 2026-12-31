# S02 — 记忆接口层（Memory API Layer）

## 元信息

| 项 | 值 |
|---|---|
| 关联模块 | jiuwen_memory/api/ |
| 最近一次修订日期 | 2026-12-31 |
| 关联特性补充 | docs/features/api/F04-memory-metadata-separation.md，docs/features/api/F05-http-memory-api-alignment.md，docs/features/api/F06-access-parameter-forwarding.md，docs/features/api/F07-access-surface-error-semantics.md，docs/features/api/F09-sdk-runtime-logging.md，[个人记忆 Portal 设计](../features/entry/F01-personal-memory-portal.md) |
| 关联特性文档 | docs/features/api/F01-memory-api-impl-design.md，docs/features/api/F02-write-infer-extract.md，docs/features/api/F03-batch-write-api.md，docs/features/api/F04-memory-metadata-separation.md，docs/features/api/F05-http-memory-api-alignment.md，docs/features/api/F06-access-parameter-forwarding.md，docs/features/api/F07-access-surface-error-semantics.md，docs/features/api/F09-sdk-runtime-logging.md，docs/features/api/F10-batch-update-api.md，docs/features/F01-system-spec-design.md，docs/features/construction/F02-dynamic-extraction-consolidation.md，docs/features/construction/F04-cc-memory-compat.md，docs/features/construction/F05-construction-spec-multimodal-design.md，docs/features/construction/F08-entity-schema-extension.md，docs/features/construction/F16-dialogue-message-roles.md，docs/features/construction/F17-local-memory-service.md，docs/features/common/F01-memory-layer.md，docs/features/common/F03-scope-space-isolation.md，docs/features/common/F08-memory-tree.md，docs/features/common/F09-log-privacy.md，docs/features/retrieval/F03-metadata-filtering.md，docs/features/retrieval/F09-query-rewrite.md，docs/features/control/F04-permission-context-routing.md，docs/features/control/F05-cloud-engine-design.md，docs/features/config/F01-config-source.md，docs/features/control/F07-collective-memory-design.md，docs/features/construction/F13-dreaming.md，docs/features/ingest/F02-assets-ingestor-boundary.md、[F04 安全能力与设计决策](../features/common/F04-security-interfaces-and-encryption.md)，docs/features/common/F11-new-trace.md，docs/features/control/F10-async-write-orchestration.md |

## 受信 HTTP 群体记忆

受信入口的 `/healthz` 在文档模式返回 `collective_document: true`，在索引模式已装配成员存储与抽取器时返回 `collective_index: true`。两者均支持按成员关系读写，只有前者提供文档操作。能力声明不代替鉴权。

索引模式的群体 `add` 可以在 `system_metadata.sources` 中附带 `role=user_context` 的先前用户原话，必须同时有本轮 `user` 来源。只有历史原话可以附带 `observed_at`，值为带时区的 ISO 8601 时间。当前轮在等待回写锁前记录的时间通过顶层 `occurred_at` 传递，后续引用复用该时间。原话参与同一批次的去敏与唯一 ID 校验，只供消解指代。适配器与服务端共用 `COLLECTIVE_MAX_SOURCE_SEGMENTS`（64 段）和 `COLLECTIVE_MAX_SOURCE_CHARS`（96000 字符），优先保留当前来源。显式日记、普通消息与文档模式沿用原有契约。详见 [F12](../features/control/F12-collective-memory.md)。

## 本机空间维护

本机空间维护的 `ensure_contributor` 要求目标空间已存在且处于活动状态；空间不存在、正在删除或不可写时抛出 `SpaceUnavailableError`（`ValidationError` 子类），Portal 返回稳定错误码并保留待确认导入计划。`ensure_membership` 对缺失空间仍按原语义创建。

## 对话消息角色

首版在**不改动 `MemoryAPI` 公开方法签名及 HTTP/CLI/MCP 协议**的前提下，通过 `system_metadata["message_role"]` 与标准 `filters` 交付对话消息角色的写入、按角色检索原话与对话抽取归因。设计取舍与验收见 [F16](../features/construction/F16-dialogue-message-roles.md)。

**写入与更新。** 单条带角色写入复用 `add` / `add_async`（传入 `system_metadata={"message_role": ...}`），整轮多条消息复用 `batch_add` / `batch_add_async`（各 `BatchWriteItem` 携带各自 `system_metadata["message_role"]`，每条消息天然落为 **1 条独立 `MemoryUnit`**，配合默认开启的 `merge_extract=True` 自动同批合并送模抽取，并由 `SimpleIngestor` 进程内模块级单调时钟保证 `t_ingest` 严格单调递增）。`message_role` 不限制为封闭枚举，开放为任意非空单行字符串（长度 `1..64`、无首尾空白、不含换行及控制字符），内置推荐标准值为 `user`/`assistant`/`system`/`developer`/`tool`，同时支持业务自定义角色（如 `planner`/`auditor`/`doctor` 等）；未提供角色时不写该键（绝不写 `""` 或 `None`）；首版仅禁止与 `continuity` 同传（违规报 `ValidationError`），不额外限制 `Modality` 或 `assets`。`message_role` 属调用方声明的内容通道，不参与鉴权、隔离或替代 `actor`/`duty`，`role="tool"` 或任意自定义角色均不表示结果已独立验证。`update` / `batch_update` 禁止通过 `patch.system_metadata`（以及 `evolve(HIERARCHY)` 的 `hierarchy_options.metadata`）写入或篡改 `message_role`（含历史兼容键 `role`，违规报 `ValidationError`）；当 `patch.content is not None and patch.content != old.content`（无论 `OVERWRITE` 还是 `SUPERSEDE`）实质改写正文时，由 Engine `_apply_patch` 自动清除 `message_role`（含历史兼容键 `role`；Schema `source_evidence` 改写正文触发 `prepare_source_update` 时随之按无角色人工改写正文重抽），仅改非正文字段或等值传入原正文时保留原 `message_role`。超长单条消息沿用 `SimpleIngestor` 预切分，所有分片自动继承同一 `message_role`。文档模式每条消息为独立单段单元，与 `LocalMarkdownStore`、`LocalWatchdog`、`edit_md_file` 兼容；`.md` 文本不持久化 `message_role`，任何人工或 `edit_md_file` 改写正文触发同步的条目重建后统一清除 `message_role`。

**按角色检索与列出。** 复用既有 `search(..., filters={"system_metadata.message_role": ...})` 与 `list(..., filters={"system_metadata.message_role": ...})`，不新增方法参数，不改动 `RetrievedItem` 结构（发言人取自 `item.system_metadata.get("message_role")`，无角色条目不含该键）。完整复用混合检索（向量 + BM25）、分片、跨空间、权限隔离、`personal` 互斥校验、隐私脱敏与 `as_of` 时间回溯；因单条消息独立落单元天然不泄露同轮其他角色原话。按角色召回原话适用于写入后建索引的原文路径：**直写**（默认 `infer` 未开启）、**中期记忆**（`infer=true, middle=true`，归档前位于 `WORKING`）与 **Schema 实体抽取**（`source_evidence`）；普通/动态路径的纯 `infer=true` 写入沿用既有语义，原文仅落 `/messages/` 环形缓存不建索引、派生事实剥离 `message_role`。索引下推规则见 [S04](S04-retrieval.md#对话原话的角色检索)。

**抽取与中期记忆。** 全抽取路径与中期连续性检测共用 `construction.message_role` 的有效消息筛选规则：普通抽取跳过 `system`/`developer`，过程记忆跳过 `system`、保留 `developer`，过滤前置至各 Evolver 入口（写 `/messages/` 之前）。整批被跳过时零模型调用、不写 `/messages/`（普通与动态路径返回空，Schema 路径仍保留 `source_evidence`）；混合批次写 `/messages/` 前先剔除忽略角色。送模保留各抽取器既有标记骨架：普通/Agent 路径仅对带角色条目追加 `[ROLE: ...]` 并以 `<message_content>...</message_content>` 围栏隔离不可信正文（转义大小写/空白闭合标签变体），仅当本批或前文含角色时将 `ROLE_ATTRIBUTION_SUFFIX` **前置插入 `system_prompt` 顶部**以覆盖基线按行判人规则，且 `AgentLlmExtractor`（含 `DocumentFactExtractor`）在 `build_candidates` 纵深拦截 `assistant`/`tool` 源的 `user_profile` 与 `preference` 候选（无角色批次 Prompt 与过滤字节级不变）；`DynamicLLMExtractor` 自定义 yml prompt 路径透传 `[ROLE: ...]` 与围栏但保持自定义 system prompt 原样不插入规则；前文（`recent_originals`）含角色时按 `(as_utc(t_ingest), unit.id)` 升序携带 `[ROLE: ...]` 与 `<message_content>` 围栏；实体抽取沿用 `[unit_id=...][role=...][speaker=...]` 契约并统一复用角色读取、过滤与 `<message_content>` 围栏（带权威 `message_role` 且无显式 `speaker` 元数据时不再从正文正则反推 speaker）；`VideoMemoryExtractor` 入口同步过滤指令角色并剥离 `NON_PROPAGATED_SYSTEM_METADATA_KEYS`。巩固抽象（`CONSOLIDATE`）、层次树（`HIERARCHY`）与去重保护同步落实角色隔离与不传播，详见 [S05](S05-construction.md#对话消息抽取与归因) / [S07](S07-common.md#对话消息角色元数据)。中期写入（`infer=true, middle=true`）按条落 `WORKING` 可立即按 `filters={"system_metadata.message_role": ...}` 召回，`MiddleToLongJob` 剔除纯指令后按话题连续性跨角色合批联合抽取，转长期后原消息独立归档退出检索并保留原 `message_role`。

```json
{"scope":{"org":"demo","space":"chat","user":"u1","session":"s1"},"items":[{"content":"周五提交可以吗？","system_metadata":{"message_role":"assistant"}},{"content":"我再想想","system_metadata":{"message_role":"user"}}],"system_metadata":{"infer":"true","middle":"true"}}
```

## Portal 视频资源（HTTP 宿主）

资源路由 `/v1/portal-videos` 与通用 MemoryAPI 分流，不增加 MemoryAPI 方法。
已装配媒体库的 HTTP 宿主开放以下操作；SDK/shared 支持资源列表、详情、分类保存和已归档图片交付，不开放浏览器上传与模型设置。

| 方法与路径（相对此前缀） | 契约 |
|---|---|
| GET `/capabilities` | 上传/解析开关、缺少组件、大小和时长限制；不代表模型推理健康 |
| GET / POST `/settings` | 读取脱敏模型设置及应用状态；带 version 保存 vision/asr 并按宿主能力热应用，宿主启用时可独立保存重启生效的 embedding，见 S08 |
| POST `/resources` | name、size、project、tags 创建服务端生成 ID 的上传预约，201 |
| PUT `/resources/{id}/content` | 单一 Content-Length 原始字节流；拒绝 Transfer-Encoding，200 |
| POST `/resources/{id}/ingest` | 空 JSON；预检并提交原生摄入，稳定幂等键，202 |
| GET `/resources` | offset/limit 独立资源分页，items/count；limit 为 1～50；可选 text/project/source/agent/category |
| GET `/resources/{id}` | 资源、任务状态及回读到的有效 CLM/ELM 文段与 tags |
| POST `/resources/{id}/category` | `{"category":"life"}`；单个固定分类，成功返回更新后的详情；复用当前用户 Scope 与写权限 |
| GET `/resources/{id}/media/original`、`/media/poster` | 受授权媒体流；单 Range 200/206，非法或多段范围 416 |
| GET `/resources/{id}/media/sprite/{generation}` | 已授权同版本雪碧图，JPEG；过期版本 404 |
| POST `/resources/{id}/sprite-preview` | 空 JSON；独立生成/重试雪碧图，202；同版本已就绪或运行中复用 |
| POST `/resources/{id}/preview` | 空 JSON；只重建静态封面，不重复摄入，202 |
| POST `/resources/{id}/forget` | 空 JSON；遗忘关联记忆并隐藏卡片，不物理删除文件 |

上传默认 512 MiB、1800 秒，仅 H.264 MP4、VP8/VP9 WebM；真实容器校验后才完成。
上传预约和总传输预算 900 秒，读空闲预算 60 秒，同一完整 Scope 同时一个上传。
视频资源 text 最长 512 字符，按文件名及有效记忆标签做 Unicode casefold 子串匹配；project
精确匹配，source 精确匹配资源来源（缺失时为 portal_video），agent 必须匹配宿主绑定 Scope 的 agent。各筛选在
资源 count 和分页之前执行，不改普通记忆正文/语义检索或计数；非法/重复查询字段拒绝。

category 仅接受 knowledge（知识与教程）、life（生活与见闻）、entertainment（影视与娱乐）、other（其他），不传表示全部。详情返回 category/category_editable；解析成功、有有效 CLM/ELM 且无需对账时才允许修改，否则 409。非法分类或额外请求字段返回 400，越域资源返回 404。初始分类来自有效关联记忆的 system_metadata.video_category；历史缺失时为 other。用户手动修改持久化为资源 category/category_manual，优先于模型分类，不改记忆正文、tags 或模型推断元数据。分类筛选与文字筛选共同作用，先过滤再计数分页。HTTP 与 SDK/shared 使用相同契约。
资源所有权来自 Cookie 会话完整 Scope，路径、payload_id/source_ref 均由服务端生成。
媒体 URL 不含凭据，GET 不触发摄入；写请求要求同源 Origin。媒体访问及关联记忆
权限约束见 S10。资源 count 不替代或改变 MemoryAPI 记忆列表 count。

解析使用 prepare_video_ingest / submit_ingest / job_status，显式 VIDEO、infer=true、
pipeline=video。持久化任务关联及原生 partial_write/retry_requires_reconciliation，
风险未核对时不允许盲目重试。原生任务重启后不自动续跑。上传、封面与解析状态独立，
缺少运行时 Embedding 配置时，capabilities.missing 包含 embedding，禁用上传与解析；
新资源预约、上传、prepare_video_ingest 与原生视频规约均拒绝，已有资源仍可查看与管理。
仅缺少视频理解/ASR 模型时可暂存上传和预览，但明确禁止提交解析。

资源摘要另含 sprite_state（pending/not_requested/running/ready/failed）与可空 sprite。
就绪 sprite 含 version、generation、frame_count、columns、rows、width、height、times、url。
times 为按序的实际成功抽帧请求时间（秒），不包含失败或空白格；不代表语义事件边界。
默认最多 50 帧、短视频每秒至多约两帧、单格 160×90、最多十列；原图按比例旋转后
缩放填边。后台雪碧图单工作者、最多三个在途任务，总生成预算 120 秒，图片上限 2 MiB。
源文件摘要或预览配方改变产生新 generation；同版本已就绪重试为无副作用复用。
旧资源启动时有界补生成前三个，其余保留 not_requested 供显式生成；中断生成标为
failed，需要重试。此恢复不提交原生解析，图片 GET 也不触发生成；授权资源列表可恢复后台归档。
页面封面、详情图片和雪碧图共用最多三个并发请求，响应体读取结束才释放槽位；
429/503 最多重试三次，等待尊重 Retry-After 并限制在五秒内，会话失效立即停止后续重试。

## SDK 接续共享配置检查

可信宿主的 Runtime 维护端口可注册已安装身份的接续连接，运行期注册与冲突约束见 [S11 的 continuity_connectors](S11-cross-agent-continuity.md#continuity_connectors)。该能力只供可信装配使用，不增加 MemoryAPI 方法或通用 HTTP/CLI/MCP 操作，不授予空间权限。

公开包导出 `sdk_continuity_runtime_identity(config: dict) -> tuple[str, str]`，返回规范化的
Registry 文件路径和有效配置摘要，供进程内 SDK 共享池判断是否可以复用 runtime。
只检查 continuity 档、single_writer、持久 fixed_path SQLite 等共享前提，不创建 runtime、
Store 或文件锁，也不授予权限。配置摘要包含默认配置与凭据真值，但不返回凭据或配置对象。
Adapter 通过该辅助函数读取共享身份，不导入内核 Config、ComponentConfig 或 SecretValue。
MemoryAPI 方法及 HTTP/CLI/MCP 请求契约不变。

## 明文读取与独立维护边界

独立维护工具不改变 MemoryAPI 的方法、参数、返回类型及公共导出。加密读取遇到明文时继续
按既有 BackendError 异常契约失败，错误信息提示显式迁移或清空；不能返回明文、空结果
或新增错误结果对象，不增加 HTTP/CLI/MCP 的业务方法及专用状态码转换。

源码部署工具 `python -m deploy.migration.encrypt` 独立提供 inspect/migrate/clear；
编排、格式校验和逐项结果属于 deploy/migration，不从 jiuwen_memory.api 导出，
也不在启动、搜索或读取中调用。部署配置、凭据、支持范围及退出码见 F04 §5.3，
底层可选维护能力见 S06。

## 文档分工

对外接口相关内容分四处维护，互不替代。

| 位置 | 记什么 |
|---|---|
| [architecture.md §6](../design/architecture.md) | **已实现**接口的清单（方法 / 语义 / 入参 / 出参） |
| `jiuwen_memory/api/` | **已实现**接口的代码（`memory_api.py` 契约，`memory_api_impl/` 实现） |
| 本文（S02） | 对外接口的详细介绍与用法：含已实现，以及已设计但尚未实现的增量；尚未实现处用 **状态：已设计、尚未实现** 标明。方法总览同时指向对应特性文档 |
| `docs/features/api/`（F01–F10） | 特性决策（为什么这样改）；不重复罗列全部方法签名。各 F 覆盖哪些方法见下文方法总览与特性文档对照 |

已设计但尚未实现的接口完成代码开发上库时：去掉本文（及受影响 F 文档）中的尚未实现标注，并把该方法（或增量入参）补进 architecture.md §6。
## 个人记忆公开接口

普通 `list(scope, ...)` 和 `search(query, context, ...)` 继续使用原返回结构。
默认个人视图复用这两个公开方法，个人模式需显式启用：

- `list` 通过 `extensions={"personal": {...}}` 传列表筛选条件及可选的
  `snapshot`、`page_anchor`、`include_lifecycle_counts`、`overview_timezone`，省略 `scope`。个人模式使用
  `personal` 中的筛选条件，不与普通 `filters`、`memory_types` 或其他扩展混用。
  MCP 的 `memory_list` 遵循同一规则。按指定范围查询时仍需提供 `scope`。
- `search` 在 `context.extensions` 传 `{"personal": {"source": "应用标识"}}`，
  `context.scope` 留空。支持 `query`、`top_k` 和可选来源。与 `spaces`、
  职责视图参数（`duty`、`task_id`、`anchor`、`view_budget`）或其他检索选项组合时，
  返回 `ValidationError`。个人结果包含各命中的完整 Scope 和排序口径。

SDK 和 HTTP Portal 共用这两个入口。API 在当前记忆实例内按认证身份发现候选范围，
并逐范围执行原接口鉴权。宿主可为新增绑定写入位置，列表与检索仍按个人可读范围查询。
Portal 可以用 project-only Scope 打开共享视图：入口校验通过后，服务端在
`RequestSecurityContext` 写入 `personal.project_space`，个人列表/检索再把同一空间的
其他作者记录纳入结果。浏览器 payload 中伪造 `personal.space` 不能放宽作者过滤；
未绑定或绑定完整个人 Scope 的 Portal 保持原个人视图。

已认证的 Portal `get` 另可读取由自己项目绑定指向的共享记录：仅当 Scope 的组织和
空间匹配该绑定，且 `user/agent/session` 均为空时，省略个人作者过滤并继续调用
`MemoryAPI.get` 做记录读权校验。该规则不改变列表、搜索或任何写入口，也不改变
`personal_scope_binding` 对其他调用的作者约束。

发现前先校验可信请求身份，随后逐范围判权。个人范围有用户标识时只选择本人；已有
共享范围中的记录还须具有可验证的作者归属。不能确认属于当前用户的记录不自动纳入。
这条规则不赋予 Portal 共享管理权限。

本机 Operator 会话是上述个人默认视图的受限例外。宿主只在
`list`、`search`、`get`、`update`、`delete` 和任务记忆三个读取入口为通过本机管理凭据校验的
请求附加 `personal.operator_view`，并把该次请求的角色提升为 ROOT；个人范围发现因此返回同
组织内全部用户、Agent 和会话 Scope。组织仍是硬边界。`update` / `delete` 必须携带显式 Scope
和记录 ID，单条更新仍使用 SUPERSEDE，单条遗忘仍使用 FORGET，并执行原有 MemoryAPI 鉴权与
入口审计。`add`、`batch_update`、配置、经验写入口和 Agent 接入不获得这次提升，Operator 也
不能把跨主体权限转交给安装令牌或聊天 Agent。

| 操作 | 行为 |
|---|---|
| list | 各范围读取完成后汇总、筛选、计数和分页，返回 PersonalPage |
| get | 读取指定范围和 ID 的当前记录，复核绑定与作者归属 |
| add | Portal 入口确定个人写入范围并标记 `source_app=portal`，再调用原 `MemoryAPI.add` |
| correct | 先复核当前记录，再调用 update(SUPERSEDE) 创建新版本，返回实际新记录 |
| forget | 先复核当前记录，再调用 delete(FORGET)，返回实际处理的 ID |
| search | 逐范围调用 MemoryAPI.search，每个结果再通过 get 读取最新授权正文和属性 |

个人列表按写入时间 `t_ingest` 倒序排列，较新的记忆优先；时间相同按 Scope 和记录 ID 固定排序，缺少写入时间的记录排在末尾。默认模式对每个候选范围执行一次授权读取，
跳过范围级拒绝，不在读取记录后吞掉鉴权或存储错误。跨 Scope 没有全局事务快照。聚合上限为10000条，超过则返回容量错误，不静默截断。
默认按偏移量分页。非零 offset 必须携带第一次读取的 snapshot，成员或来源变化时返回冲突，要求重新分页。
snapshot 检查成员和来源，不冻结正文，详情仍需重新读取。

交互式浏览可改用 `extensions.personal.page_anchor` 读取最新列表中相邻的记录。
此时请求 offset 必须为 0，snapshot 省略或为 null。锚点只接受 `{"after": key}` 或
`{"before": key}`，其中 key 为按顺序排列的六个或七个字符串
`[org, space, user, agent, session, unit_id, t_ingest?]`，最后一项记录 ID 非空；第七项存在时为记忆写入时间 ISO 字符串，用于时间倒序定位。六段格式继续接受以兼容旧客户端。锚点只提供排序位置，
不参与身份、范围发现或授权。按当前授权和全部筛选条件计算结果后，取严格晚于边界的前
limit 条，或严格早于边界的最后 limit 条，均按原顺序返回。边界记录可已移除。
指定方向已经没有记录时，向后翻返回当前末尾至多 limit 条，向前翻返回当前开头至多
limit 条。空列表返回空页。每次重新计算 count 和 snapshot，已浏览区间内新增的记录
需往回翻或刷新查看。需要检测整批结果一致性的调用方继续使用默认快照分页。

### 列表筛选与选项

所有条件在完整授权集合上执行，再计算 count、snapshot 和分页。来源、Agent、项目及
分类选项从筛选前的完整集合生成，不能只使用当前页。None 表示不限制该条件。

| 参数 | 匹配对象 | 空字符串的含义 |
|---|---|---|
| source | 解析后的来源应用：优先 system_metadata.source_app，其次 continuity_connector、author_agent、author_principal 的历史安装身份回退 | 未标注来源 |
| agent | scope.agent，agent_label 仅作显示名 | 未指定 Agent |
| project | system_metadata.project 优先，coords.project 兜底 | 跨项目／未标注 |
| tier | MemoryTier.value | 不接受空串，须使用有效枚举或 None |
| memory_class | system_metadata.memory_class，可传单个字符串或非空字符串数组，数组匹配任一分类 | 未分类 |
| memory_type | 通过原列表接口按类型筛选和鉴权，例如 `experience` | 不接受空串 |
| collective_destination | `all` 为全部群体记忆，也可指定 `project`、`team`、`group`、`agent` 或 `user_profile` | 不接受空串 |
| team_label | 群体抽取的 `system_metadata.team_label` | 无内容标签 |
| lifecycle | active／superseded／forgotten／archived；None 为全部状态 | 不接受空串 |
| query | 正文或标签的大小写不敏感子串 | 不增加文字条件 |

MemoryTier 完整枚举为 working、core、episodic、semantic、procedural、archival。
记忆分类为独立字符串，支持自定义类别；tier=archival 与 lifecycle=archived 是不同维度。

PersonalPage 返回 items、count、snapshot、sources、agents、projects、memory_classes 和
从零开始的 offset。页尾位置由 offset 加 items 的实际长度得到。
传 `include_lifecycle_counts=true` 时，`lifecycle_counts` 返回应用其他筛选条件之后、
应用状态条件之前的各状态计数。
agents 在 Python 接口中是一组 `(id, label)` 元组，HTTP 返回对应的二元素数组。
其他选项集合使用字符串。

传入 IANA 时区名 `overview_timezone`（如 `Asia/Shanghai`）时，`PersonalPage.overview`
汇总与状态计数同一范围的记录，适用其他筛选条件，在状态筛选和分页之前计算。
省略或传 `None` 时该字段为 `None`，无效时区返回 `ValidationError`。

| 概览字段 | 统计口径 |
|---|---|
| `start_date`、`daily_counts` | 从起始本地日期（YYYY-MM-DD）至今天，按日期升序固定返回 365 个计数，空日为 0。所有状态按 `temporal.t_ingest` 归日，无时区时间按 UTC 解释，缺失写入时间的记录跳过。 |
| `source_counts` | 仅有效记录，键为来源应用，空串代表未标注来源。各来源计数之和等于同一范围内的有效记录数。 |

### 个人检索

来源过滤先于候选数量截取。个人全量检索显式包含全部项目及缺少项目字段的旧 KV 记录；
每个候选 Scope 按作者条件分页读取授权记录后，使用与列表、详情完全相同的记录解析规则
识别来源。来源查询不要求当前 `continuity_connectors` 仍登记该历史连接，也不把格式
匹配当作安装身份验证。只有解析结果精确等于请求来源的记录计入 10000 条候选预算；
显式 `source_app` 与历史字段冲突时以显式字段为准。最终以精确命中的 unit ID 限定召回，
并继续执行原有 Scope、权限、内核策略及 top_k 截断。普通 MemoryAPI.search 的默认项目
行为不变。

个人检索的每个子查询须在 top_k 截断前限定到精确绑定 Scope（包含 session）的已授权
记录集合，来源与作者过滤也须先应用于候选集合。需要按条复核角色证据的记录按普通检索
规则排除在召回候选之外，列表和详情继续按原规则检查证据。返回定位符必须能在同一 Scope
严格回读。普通文档召回跨 session 的行为
不变。个人检索候选总量上限为 10000，文档模式还受 SQLite 连接的查询参数上限约束。
无法取得完整候选快照时明确失败，不丢弃异常
命中后把剩余结果当成完整结果。

个人检索从各个 Scope 的排名中轮流取结果，再截取 top_k，响应的 scores_comparable
为 false。分组以完整 Scope 为准。子查询失败返回错误，不能
将部分结果当成完整结果。返回正文、摘要及 metadata 来自刚通过鉴权的原记录。

## 配置管理公开接口

`assemble_managed_runtime` 和 `assemble_managed_server_runtime` 接受可信宿主提供的
配置存储、可管理的具名 LLM、地址策略及授权回调，在同一次装配中返回 configuration。
`ManagedConfiguration.read`、save、test_model、retry_publication 每次调用都要求授权回调明确放行；
宿主负责校验可信身份、实例权限及审计。保存返回持久版本和 applied，不返回密钥。
此能力不改变通用 admin_set 的行为。

`HttpServer.build_personal` 在同一个 Runtime 中提供个人记忆和配置接口。普通 HTTP
启动时自动发现个人记忆范围，安全配置声明固定个人身份时才会自动定位配置库。
SDK 和 HTTP 共用定位顺序，优先使用文档根目录，其次使用实际加载的配置文件路径。
可信宿主可以显式接入配置存储和授权。

本机 Local 服务使用 service.yaml 旁的私有版本化覆盖库，并在同一个服务 Runtime 中
装配配置接口。只有本机 operator 和状态为 connected 的 JiuwenSwarm local_token 安装
可以读取或保存模型设置；其它宿主安装令牌不能编辑服务模型配置。
Portal 保存的覆盖由本机服务持久化并热应用。
Swarm 的全局默认 LLM 写入本机 service.yaml，凭据通过私有数据库中的加密引用恢复；
已有 Portal 手动覆盖仍优先。Swarm 本机 capture 可以携带当前会话的模型端点，仅供该请求
使用，不更新全局默认值、Portal 覆盖或回合账本。

所有候选位置都无法创建配置库时，记忆服务仍可运行，页面无法编辑设置。已有的保存配置
无法读取时，启动报错。字段校验、版本、凭据和应用规则见 S08。

## HTTP 托管配置接口

这组接口使用与现有 HTTP API 相同的认证方式，也接受 Portal 浏览器会话。
当前实例的 `ManagedConfiguration` 决定调用方是否有权读写，以及哪些配置项可以管理。
`fields` 列出当前开放的配置项；`changes` 和 `restore` 使用其中的完整配置键。
当前可写项来自已装配的 LLM 字段。响应禁止缓存。

| HTTP 路径 | JSON 请求 | 主要响应字段 |
|---|---|---|
| `POST /v1/read_config` | 空对象 `{}` | 未装配配置管理时返回 `available: false`。可用时返回 `available: true` 及 `version`、`applied_version`、`apply_state`、`fields`、`instance` |
| `POST /v1/save_config` | 保存并应用时传 `version`、`changes` 和可选的 `restore`。应用失败后可单独发送 `{"retry": true}` 重试应用最新已保存版本 | `version`、`applied` |
| `POST /v1/test_config` | 传 `model`、可选的 `changes` 和 `restore`，基于当前草稿测试模型连接；不保存、不应用、不改变版本 | `{"ok": true}` 或 `{"ok": false}`；探活失败不返回上游异常正文或凭据 |

## Portal 页面操作与接口对应

浏览器使用同源 JSON POST。页面通过会话获取认证身份，使用 Scope 和记录 ID 定位已有
记录。服务端按当前身份检查记录归属和权限，历史记录缺少用户标识时还会核对作者。
普通 HTTP 客户端继续使用原认证、请求和返回格式。
本地 Swarm 安装会话的画像读写、手动整理和整理状态查询使用服务端核实的安装项目及其用户。

| 页面操作 | HTTP 路径 | 请求内容 | 主要响应字段 |
|---|---|---|---|
| 列表、筛选和概览 | `/v1/list` | `offset`、`limit`；筛选、分页快照和概览计数选项放在 `extensions.personal` | 个人列表原始结果；浏览器会话额外取得 `add_context`，包含 `agent` 和 `agent_locked` |
| 读取记忆摘要 | `/v1/profile_summary` | 空 JSON 对象 | `available`，可用时返回 Markdown `body` 与 `revision` |
| 保存记忆摘要 | `/v1/profile_summary_edit` | Markdown `body` 与读取时取得的 `revision` | 保存后的 `body` 与新 `revision`；版本冲突返回 409 |
| 语义检索 | `/v1/search` | `query`、`top_k`；来源放在 `context.extensions.personal.source` | `items`、`scores_comparable`；每个命中携带 `scope` 和 `item` |
| 读取详情 | `/v1/get` | `scope`、`unit_id` | 一条 `MemoryUnit` |
| 新增记忆 | `/v1/add` | `content`、`scope`（只允许选填 `agent`）、可选 `system_metadata.project` | 新增的 `MemoryUnit` 数组 |
| 纠正记忆 | `/v1/update` | `scope`、`unit_id`、`patch.content` | 新版 `MemoryUnit`，通过 `supersedes` 指向旧版 |
| 遗忘记忆 | `/v1/delete` | `selector.scope`、只含一个 ID 的 `selector.unit_ids`、`selector.mode: "forget"` | 已遗忘的 ID 数组 |
| 配置 | `/v1/read_config`、`/v1/save_config`、`/v1/test_config` | 见 HTTP 托管配置接口。跨进程共享页面为指定实例的请求附加 `instance_id` | 同上。跨进程共享页面用空请求体调用 `read_config` 时返回 `instances`、`default_instance_id` |
| 经验列表 | `/v1/experience_list` | 可选 `query`、`category`、`source`、`agent`、`project`、`lifecycle`、`offset`、`limit` | `available`、`items`、`count` 及筛选选项，`query` 匹配 `title` 或 `content`，`category` 使用原始英文标识。`lifecycle` 缺省为 `active`，传 `null` 查询全部状态，也可指定 `archived`、`superseded` 或 `forgotten`。排除运行摘要 |
| Local 整理经验 | `/v1/experience_consolidate`、`/v1/experience_activity` | 空对象。限 Portal 会话，经服务端核实目标空间和整理权限 | 返回最近或运行中的任务状态。已提交时附带 `at`、`automatic`、`participating`、`merged`、`retired`。仅成功且新建技能文件时附带 `skills_created` 和宿主可提供的 `skill_directory`（绝对目录路径）。不返回经验正文或任务 ID。有权限时经验列表也附带相同结构的 `dreaming` 和独立的 `can_view_skills` 开关 |
| Local 生成的技能 | `/v1/experience_skills` | 可选 `query`、`days`、`offset`、`limit`，仅限绑定空间且有经验读取和整理权限的 Portal 会话。`days` 仅接受整数 0（默认，不限时间）、7 或 30，表示从请求时刻回溯的天数 | 按名称或描述及生成时间筛选，返回筛选后的总数 `count` 和当前页 `items`。每项含 `name`、`description` 和 `created_at`，按生成时间倒序 |
| Local 技能详情 | `/v1/experience_skill` | 仅接受技能名 `name`，与技能列表同权，不接受路径 | 在列表字段外返回去除内部空间标记的 `content` 和同版 `zip`（Base64，包内仅 `<name>/SKILL.md`）。其他空间的技能返回 404。本机操作者还会收到 `revision`（正文 UTF-8 的 SHA-256）和 `install_targets`（同空间客户端的 `target`、`host`、`variant`、`label`、`install_status`）。按实际目录判断可安装 `available`、同版已装 `already_installed`、同名冲突 `conflict` 或不可用 `unavailable`，查询不创建文件 |
| Local 手动安装技能 | `/v1/experience_skill_install` | 仅限本机操作者的回环浏览器请求，同时满足技能详情权限。只接受 `name`、预览的 `revision` 和不重复的 `targets`（1–64 个安装 ID）。服务端重读草稿并复核接入记录，不接受正文或路径 | 参数或技能头格式不合法返回 400，缺少权限返回 403，找不到当前空间的草稿返回 404，版本已变返回 409。`results` 按安装 ID 分别返回 `installed`、`already_installed`、`conflict`、`unavailable` 或 `failed`。同名文件不会被覆盖 |
| 经验详情 | `/v1/experience_get` | `unit_id`、可选 `lifecycle`（默认 `active`，须与条目实际状态相同） | 列表和详情均独立返回 `title`、`content`、`category`。仅有效经验详情提供反馈、可读的来源与关联技能。标题优先读取 `md_title`，兼容旧 `title`，无标题时返回空串，由页面按普通记忆规则显示正文首行 |
| 个人评价 | `/v1/experience_rate` | `unit_id`、`choice`（`helpful`、`neutral`、`harmful`、`clear`） | 任务反馈汇总及当前用户的评价 |
| 任务目录及搜索 | `/v1/task_memory_catalog` | `state`（`all` / `open` / `closed`）、`query`、`search_records`、`limit`、`task_cursor`、`record_cursor` 均可选 | `available`、`reason`、状态计数、独立分页的 `tasks` 和 `record_hits` |
| 任务记忆列表 | `/v1/task_memory_records` | `task_id`，Operator 跨空间时必填 `space`；可选 `source_key`、`query`、`order`（`graph` / `timeline`）、`cursor`、`limit`、`focus_record_key` | 任务摘要、来源选项及分组计数、记录摘录和分页；定位键与分页游标不能同时提供 |
| 任务记忆详情 | `/v1/task_memory_record` | `task_id`、`record_key`，Operator 跨空间时必填 `space` | 经重新授权的记忆正文、来源、入库时间；不存在或不可读的关联返回 404 |
| HTTP 宿主取得页面链接 | `/portal/api/launch` | 使用原认证凭据，可带 `write_target`（`space`、`agent`、`session`）和 `experience_space` | `portal_url` |
| 浏览器兑换会话 | `/portal/api/bootstrap` | `token`，可选 `embedded` | 普通独立页面建立 HttpOnly Cookie。iframe、跨进程共享页面以及绑定经验或任务空间的页面返回页签级 `session_token`。共享页面另返回 `shared: true`，只有绑定经验空间时返回 `experience_bound: true` |
| 本机 Agent 接入 | `/v1/agent_connections` | 同源浏览器会话。`action` 可取 `status`、`scan`、`enable`、`disable`、`connect`、`disconnect`、`verify` 或 `set_launcher`。接入提交 `target: <connect_target>`（已有安装）或卡片的 `target`（首次接入或断开后）；断开提交卡片的 `target`，验证提交 `target: <verify_target>`。确认替换时提交布尔值 `replace: true` 和该次确认结果的 `replacement_token`。`set_launcher` 提交 `target: <该实例在当前扫描快照中的 instance_target 或 target>` 与 `path: <目标 Host 接受的本地绝对可执行路径>`；服务端按当前快照唯一绑定实例，校验路径属于目标 Host 的公共启动器名称且当前用户可执行，保存该实例的本地启动器覆盖并触发一次重新扫描，不修改自动接入设置或持久扫描授权 | `availability`、`auto_connect`、`scanned`、`busy`、`clients`、最近的操作结果 `issues`；需要替换时另返回 `confirmation` |

接入接口属于 Portal。`availability` 为 `unsupported`（当前实例无法管理 Agent（如进程内 SDK））、`unbound`（本机服务会话未获管理授权）、`uninitialized`（可直接扫描）或 `ready`。本机管理会话返回服务目录 `service_home`。待初始化时还返回首次创建服务使用的 `document_root`。此时 `scan` 只产生本次发现结果，`connect` 和 `enable` 需要在用户确认目标目录后提交布尔值 `initialize: true`。本机常驻服务使用自己的数据目录。固定个人身份的 HTTP Portal 状态包含 `service_url`。支持单次扫描、逐个接入、验证和断开，也可通过 `enable`、`disable` 管理当前实例的定期扫描授权。开启时立即批量接入，此后服务运行期间约每 24 小时检查一次。HTTP 实例已经初始化，拒绝 `initialize: true`。其它会话按实例能力或授权返回支持清单。初始化发现服务配置已存在时返回 409，页面可重新读取状态。

`scan` 对客户端配置只读，由获准管理 Agent 的用户主动发起，授权仅限本次操作。后端能够根据本机安装信息确定首次配置位置时，也可返回 `available`。创建客户端配置属于用户选择的单卡接入或已获授权的自动接入。

已接入且本轮探测确认可用的单实例卡片带有 `connect_target`。显式 `connect` 先只读检查所选实例的记忆 MCP：没有同名项时按普通接入执行；存在其他服务、用户编辑或归属不明的项时，返回
`issues: ["replacement_required"]` 和 `confirmation: {host, target, items, replacement_token}`，不创建安装记录、令牌或空间，也不修改宿主文件。接入替换的 `items` 每项包含 `layer`（`mcp` / `skill` / `hook`）、`path`、`name` 和 `action`（`replace` / `remove` / `transfer`），只展示可安全呈现的处理对象；不返回完整旧配置、环境变量或凭据。`replacement_token` 是本次完整计划（含会受影响的旧记录范围）的不透明摘要。调用方不得只根据布尔 `replace` 重试，必须原样提交上次结果中的两个值。

确认期间服务端不持有实例锁或文件锁。收到确认后重新探测并核对目标身份和三层完整计划：实例已就绪时按正常接入执行；清单或受影响记录变化时再次返回新确认结果；目标消失或身份变化时返回 `target_changed`；解析、权限、锁定或验证错误保持原错误类型。宿主 writer 在自身文件锁内再核对所属层条目。Hermes 插件计划绑定实际文件摘要和受管凭据摘要，只在令牌中携带内部校验信息；执行前变化时拒绝按旧确认清理。确认后的执行是一个跨层事务：MCP、Skill 和 hook 全部写入并验证成功，并且包含有效条目的 `connected` 记录成功落盘后才算提交；`merge()` 返回或单层验证通过都不是提交点。提交前任一层写入、验证或最终记录保存失败，都恢复写前配置和插件原目录与字节，保留并发修改与全部旧记录。Hermes 备份覆盖这一完整区间；提交前失败仅恢复本次移走或发布的目录，目标被其他操作改变时保留当前目录和原备份并报告未完成，提交后才删除备份；备份删除失败不回滚已提交的连接。其他 MCP、用户自定义 hook、旧服务令牌和记忆不动。Portal 的 `enable` 和自动扫描在接入前也执行同一只读替换检查；遇到任何非空替换计划都要求用户确认，包括只有一条完全匹配 `disconnected` 记录的 `known_residual=True`，不修改宿主文件、不创建安装记录，也不累计自动接入失败次数。`scan include` 只恢复自动接入资格，不授予免确认替换权。只有用户明确点击 Portal 单卡 `connect`，或前台交互式 CLI 扫描真实提供可交互确认回调时，才可向共享判定授予完全匹配残留的免询问复用能力；`--yes`、无 TTY 前台扫描、后台扫描和 `enable` 都不具备该能力。扫描、`enable`、后台或无人值守请求自身不接受替换确认，不能自动替换。

可证明的系统残留不重复询问：所选实例只有一条 `disconnected` 安装记录，且当前 MCP、受管 Skill 和 hook 与记录保存的受管内容完全一致时，显式 `connect` 清理该残留、复用安装 ID 并换发令牌；共享 Skill 中其他活动安装的合法所有者不算额外残留。Hermes 受管插件还须以实际文件摘要和受管凭据与安装记录一致证明未被修改；缺摘要或无法核验的记录不参与免确认回收，但不阻断普通接入、验证或断开。用户明确确认替换并全部验证成功后，服务端删除同宿主、同实例下被替代的全部旧断开安装记录目录，不再保留混合层记录的局部条目；其他实例和仍被当前安装使用的共享 Skill 所有者继续保留。旧记录删除失败不回滚连接；DSH 唯一定位的当前连接继续提供验证、断开与显式旧记录清理，不把同实例的断开历史当作活动冲突。没有活动连接时，DSH 断开记录（包括上次断开清理未完成）仍允许显式接入进入只读预检，按实际配置返回替换确认或复用原身份，不再在确认前直接判冲突。清理计划仅在当前连接配置完整、剩余记录均属于同一配置根和具体 profile，且实际 MCP、Skill、hook 均已不含旧条目时生成；MCP、hook 和 HTTP 地址须取自当前连接记录及其实际服务，不从浏览器请求补全。用户确认后按明确记录的 ID 删除，不改写宿主配置、不换令牌、不保存上次确认。再次删除失败保留当前连接和新的清理入口。后续断开留下完全匹配的残留时不会因旧断开历史重复询问。未确认的多条断开记录、内容变化、额外受管项或无法核对原记录时回到 `replacement_required`；没有实际残留的断开记录仍按普通重连处理。

`verify` 先重新探测宿主，并在验证成功、握手失败或宿主未发现时返回本次发现快照，供当前 Portal 进程同步刷新卡片状态。验证未发现对应实例时返回 `host_not_found:<install_id>`，保留接入记录与配置；用户可主动断开接入。不需要先单独执行扫描，也不因此开启定期扫描授权。

每张卡有 `host`、`variant`、`status`、`found`、`hooks`、`launcher_supported` 与服务端解析的 `target`。`launcher_supported` 表示该宿主支持操作者指定本地启动器；Codex、DSH、Hermes 为真，不接受该覆盖的宿主为假。同名实例可带 `label` 区分。已接入且开启钩子的 Codex 还返回 `capture`。状态为 `unscanned`、`missing`、`available`、`unverified`、`connected`、`failed`、`disconnected` 或 `not_ready`。`available` 表示已发现可配置的客户端。`not_ready` 表示本轮找到了可识别的配置或安装证据，但尚不满足接入条件；卡片没有操作 `target`，`issue` 说明缺少安装证据或客户端尚未完成初始化。它另带基于完整实例身份（DSH 含配置根和 profile）的服务端不透明 `instance_target`，用于校验旧页面的 `connect` 请求和重新探测，不授予接入或替换权限；`launcher_supported` 为真时，用户可通过 `set_launcher` 为该实例绑定实际启动器并重新扫描。已有安装被本轮未就绪结果匹配时，其 `unverified` 或 `failed` 卡片也带同一 `instance_target` 供启动器补录。`instance_target` 只能来自当前 Portal 进程完成的扫描或验证；磁盘历史快照可以继续生成展示卡片，但不得生成 `instance_target` 或授权 `set_launcher`。`connected` 表示上次接入或验证已完成握手并列出记忆读写工具，且本次服务进程内的扫描仍发现对应宿主实例；扫描完成后，安装证据缺失时显示 `unverified`。重启服务后，磁盘上的发现快照仅作历史展示，既有安装在本进程完成新扫描前显示 `unverified`。`unverified` 也表示既有安装尚无验证记录。`failed` 卡片的 `issue` 说明失败原因。有 `verify_target` 的记录支持原位验证，共享安装可共用此值，单独断开的 `target` 仍为空。首次接入检查失败时，可使用扫描目标重试接入。扫描、接入、验证和 `set_launcher` 可以返回 `busy: true`，页面随后通过 `status` 读取结果。接入和验证核对客户端当前配置目录。入口对 `connect` 接受当前可操作目标或同一实例的 `not_ready.instance_target`；`verify`、`disconnect`、未知目标和另一实例继续拒绝为 `client selection changed`。用户选择的目标仍是同一实例但尚未就绪时，工作进程重新探测后返回 `host_not_ready:<host>:<reason>` 并刷新卡片，不启动接入；只有目标标识不在本轮探测中或身份变化才返回 `target_changed`。断开核对安装记录并清理该记录指向的原目录。单次扫描只在已有有效发现快照且扫描完整时刷新快照。单次扫描、接入、验证和 `set_launcher` 均不授予定期扫描权限；`set_launcher` 保存的单实例覆盖只修正该实例后续探测使用的实际启动器，不扩大扫描目录，也不把该实例升级为后台自动接入候选。

此外，空闲状态下的 `status` 对本进程已发现、此前已验证的单实例只读核对 MCP 配置。配置不再匹配当前服务时返回状态 `not_connected`，`target` 和 `connect_target` 均为当前实例的探测标识，不返回 `verify_target`；不改变安装记录、凭据或历史导入资格。用户可直接从目标 Portal 发起接入，若有待替换配置则沿用 `replacement_required` 确认流程，不要求源服务仍在线或先断开。切回时可复用目标服务中仍有效的安装身份；这一状态核对不执行 MCP 握手。

DSH 卡片的 `variant` 为 `desktop` 或 `web`，分别对应桌面版和 Web UI。接入归属以规范化配置根和具体 profile 为单位；不同配置根的同名 profile 是不同实例，各有一张卡片。同一配置根下分别接入的两个客户端使用各自的安装，验证和断开使用各自的标识。只接入 Web UI 时可直接导入同根官方会话。旧 `profile=default` 共享记录不再作为具体 profile 的有效归属：仍占用 profile 的活动记录按冲突卡处理，用户须使用现有断开命令清理旧 ID 后分别接入；无残留且已断开的旧记录不占用 profile，也不参与重新接入。

同一 DSH 实例存在活动的旧共享记录、多条 `connected`/`installing` 记录，或活动安装与跨 profile 的保留条目并存时，服务端在当前管理会话已获准读取该实例状态的前提下合并为一张冲突卡并返回 `conflict: true`、`install_ids`，状态为 `failed`，`issue` 为 `host_config_conflict`。此时 `target` 必须为 `null`，不得返回 `verify_target`；`install_ids` 只列出该实例的相关安装标识，不含令牌或其他凭据。客户端必须在 `conflict: true` 时隐藏接入、验证和断开操作，提示用户先核对并清理冲突记录，不得从这些标识中自行选择一条继续操作。历史导入与接入冲突相互独立：完整扫描结果中存在恰好一条状态为 `found`、带历史根与可导入类型、且具有该卡片归一化来源键的有效来源时，冲突卡仍返回 `import_target` 和 `history_importable: true`，客户端保留导入操作；不存在这类唯一有效来源时不返回 `import_target`，`history_importable` 为假并隐藏导入操作。只有断开历史而没有活动安装时不伪造冲突卡：单条和多条断开记录都可重连，以最新一条记录作为本次接入身份；当前补丁与唯一记录逐项一致时直接复用，其余同名配置均先返回 `replacement_required`，用户确认后替换。唯一活动连接旁存在同实例的断开记录时仍显示该连接的验证和断开操作，不提供 Portal 旧记录清理入口；旧记录由本机交互式 `jiuwen-memory cleanup <install-id>` 核验清理。

断开已撤销连接但清理未完成时，`issues` 返回 `cleanup_incomplete`。本机服务对唯一对应的断开安装记录提供清理命令文本；清理未完成的 DSH 断开历史本身仍给出显式重连入口，进入预检后再确认实际残留或旧记录退役。HTTP 实例及多条冲突记录不凭空生成可执行的清理目标。

再次对已连接的具体 profile DSH 实例执行 `connect` 时复用原安装记录和令牌，并重新执行幂等配置验证与缺失修复；不创建第二条安装，也不轮换已有令牌。活动旧共享记录不执行修复或迁移，返回 `connect_failed:dsh:host_config_conflict`，由用户显式断开后重新接入具体 profile。托管条目被用户修改或归属不明时，普通后台路径返回 `connect_failed:dsh:host_config_conflict` 并保留原文件；管理 Portal 和交互 CLI 的显式接入先返回 `replacement_required`，确认后只替换已展示的当前 profile 项。表单或 CLI 显式传入不同接入参数时不把 `connect` 当作策略修改入口，返回未应用原因并保持现有连接不变。

卡片上的 `import_target` 是供任务关联和历史导入使用的来源键，不依赖接入状态。`history_importable` 只在完整扫描结果中存在恰好一条状态为 `found`、带历史根与可导入类型的来源具有该归一化键时为真；判定发生在卡片去重之前，与 `import_sources()` 共用同一资格与唯一性规则。只有 `suspected`、`not_ready` 或重复合格结果都不显示导入入口，后端同样拒绝；DSH 同配置根的 `not_ready` profile 可复用另一个唯一 `found` profile 解析出的共享来源。来源键由宿主与规范化后的探测实例字段生成；WorkBuddy 项目作用域安装复用同 edition 的用户级历史来源。请求 `options` 时使用该键；预览、确认和状态查询继续使用它。来源未接入或已断开时仍可预览和导入。每次请求重新探测来源，路径或可选范围变化时返回 409，调用方重新获取选项和预览。

接入失败时，`issues` 中的 `connect_failed:<host>` 标明受影响的宿主。本机服务拒绝创建项目空间或授予成员资格时返回 `connect_failed:<host>:project_space_denied`，页面据此显示 HTTP 403。Portal 自动接入、用户主动发起的 `connect` 需要先取得替换确认时返回 `replacement_required` 与 `confirmation`，不能同时报成普通失败或修改配置。自动扫描把待替换项作为待确认结果而非失败累计；CLI 后台扫描等待确认返回退出码 `0`，前台扫描等待确认表示本次接入未完成并返回非零，但不改变 `failures`/`manual`。服务重启或定时扫描保存的发现快照在用户打开或刷新 Portal 时仍可生成同一确认；快照保存实例的 `auto_connect_eligible`，待替换预检只消费与真实后台接入相同的后台候选，缺字段或非布尔值按 `false` 处理。状态查询派生确认与真实后台接入共用同一 `known_residual` 和令牌判定，并只返回首个待确认项；确认并接入后下一轮继续返回下一个。Portal 只缓存手动 `connect` 返回的确认与 `replacement_required`；`enable`、定时扫描和其他自动结果不缓存这两个值，自动确认始终由当前 `grant` 和最新快照派生。关闭自动接入、撤销或修改扫描授权后，下一次状态查询不再生成自动确认及对应提示，手动 `connect` 的操作态不受影响。派生预检只在当前请求上下文使用扫描授权单保存的 `JIUWEN_*_HOME`，不回退原生键、不修改进程环境；显式环境变量优先于恢复范围和授权单目录。真实冲突或不可解析错误映射为已有 `connect_failed:<host>:<code>` 等 issue，不静默吞掉；只有目录或实例已失效的 `ValidationError` 跳过当前候选，不影响客户端列表和其他候选。`suspected`、`not_ready` 和未发现实例不参加预检。无人值守执行本身不能确认替换；没有 Portal 确认入口的后台写入仍保留冲突。

本机 Codex、DSH、Hermes 的标准旧版 MCP 配置若只记录 `JIUWEN_MEMORY_INSTALL` 而没有服务目录，
且不满足当前安装的精确归属检查，返回 `connect_failed:<host>:legacy_host_config`，卡片的 `issue`
同为 `legacy_host_config`。Hermes 旧版裸 `python` 启动形式也属此类。此状态表示归属不明，
不是可自动接管的失效安装；客户端须提供备份、核对原服务归属及手动补全目录和解释器路径的指引。
确认原连接已废弃且属于当前服务后，用户可在宿主配置中补充真实 `JIUWEN_MEMORY_HOME` 与解释器
绝对路径，再重新接入。不能以当前目录查不到旧 ID 作为跨服务认领依据。

Codex、DSH、Hermes 和 WorkBuddy 的普通重连可自动恢复指向当前服务目录、旧安装目录已不存在且形态完全标准的历史 Local MCP 配置，也可恢复指向平台旧默认 Local home 且该旧目录中安装同样已不存在的标准死注册。接入预检按同一规则排除可自动恢复的标准死注册及其关联失效归属，不要求替换确认。仅认可生成的宿主安装 ID、标准启动参数和环境字段，宿主补写的等价默认字段（`enabled: true`、`disabled: false`、`transport: "stdio"`）不视为自定义修改，陈旧条目识别、旧版迁移引导与 WorkBuddy 接入预检的归属比较采用同一口径（替换令牌与写入前复核仍精确校验原始配置）；其他服务目录、旧默认目录中仍有安装、仍有安装目录及自定义配置继续报冲突。需要替换归属不明、被用户修改或属于其他服务的同名项时，管理 Portal 和交互 CLI 先返回 `replacement_required`，确认后只替换本次展示的配置。恢复不扩大断开或回滚的归属范围；WorkBuddy 合并与回滚的归属比较忽略相同的等价默认字段，其余用户修改保留；Hermes、Codex 回滚与 DSH 有快照时仍精确比较整个条目，不放宽其删除条件。WorkBuddy 的受管条目已从有效配置中删除时视为已清理。恢复共享 Skill 时，仅将本次确认失效的旧安装归属替换为当前安装；原有内容摘要校验、
其他安装归属与每层失败恢复保持有效，避免断开最后一个有效安装后仍因失效归属保留 Skill。

#### 任务记忆

三个任务入口只接受已认证的同源 Portal 会话。HTTP 用 `http.portal_task_space` 绑定空间；本机服务优先读取已认证安装的固定项目。SDK 宿主通过 `launch_url(task_space=...)` 绑定，SDK Provider 可配置 `portal.task_space`。组织取自认证身份；共享 Portal 固定使用签发链接的 Provider。浏览器不能指定 Scope、凭据或实例。绑定目标安装的本机 Operator 会在会话签发时固化安装项目，并在每次任务请求复核安装连接状态、令牌、主体和项目；任一不一致返回 403，不把已打开页签静默切换到重新连接后的新项目。没有空间绑定或运行时未提供任务能力时，目录返回 `available: false` 与 `space_unbound` 或 `task_memory_unsupported`；权限错误仍正常返回。仅真正未绑定目标的独立 Operator 聚合当前组织已登记的全部空间，任务和正文命中增加 `space` 字段；空间超过 1000 个时目录返回 `space_budget_exceeded`，不静默返回部分空间。

目录默认只读摘要，按不区分大小写的子串匹配标题、描述，按标题和 ID 排序。非空关键词且 `search_records: true` 时，另外在符合状态筛选的任务中搜索获授权的记忆正文；完整任务 ID 始终直接点查摘要并应用状态筛选，状态计数为 `null`。其他查询的状态计数基于空间内可见任务。

Operator 跨空间目录返回的每个任务和正文命中都带 `space`。页面打开详情、刷新记录或读取单条正文时必须原样回传该 `space`，服务端据此直接构造一个 `Scope` 并执行一次记录读取，不再按全部空间逐条探测任务。已绑定单一空间的 Portal 可以省略 `space`；未绑定空间的 Operator 请求缺少 `space` 时返回参数错误。

目录超预算时返回 `available: true`、`reason: catalog_budget_exceeded`、空分页与 `null` 状态计数，页面仍允许按完整 ID 查找。正文搜索超预算时返回 `reason: record_search_budget_exceeded`，保留任务摘要结果，正文分页为空且不代表没有命中。正常结果的 `reason` 为 `null`。单个任务的列表超限返回 `422 TaskMemoryBudgetError`。上述超限不归类为临时后端故障。

搜索结果与来源计数先授权、排序及过滤，再分页。`limit` 为 1–50，默认 20。游标绑定当前查询条件和授权结果，变化后返回 409，客户端从第一页重载。列表返回独立的正文开头和关键词摘录；图谱、时间线和单条详情共用 S11 的记录投影。没有任务关闭或绑定写入动作。

#### 第三方 Agent 经验查询

Local 和受管个人 HTTP 客户端可用 `agent_memory_experience` 提交 `query`，分别使用安装项目和服务端绑定的经验空间，沿用当前凭据与内核检索鉴权。客户端不能指定其他身份或空间。工具只查询经验，不修改普通查询默认行为。主动写入仍使用 `agent_memory_submit_experience`。

#### 第三方 Agent 历史记忆导入

固定个人 HTTP Portal，以及声明项目共享能力的 Local Operator Portal，提供浏览器专用
`POST /v1/agent_import`。接口要求当前管理会话及本机回环访问。请求使用来源卡片的
`source_key`（发现卡片的 `import_target`，不依赖接入状态）；服务端决定来源目录和目标范围。本机 Operator
使用现有会话身份，目标由 Local 的 `local.org` 和 `local.default_space` 决定。管理会话的
`agent_connections` 状态附带 `history_import`、按来源键索引的 `import_jobs` 以及当前目标
范围内的 `import_tasks`。同一目录下的 DSH profile 共用一个来源键。
声明项目共享记忆能力的 Local Operator Portal 将历史导入目标项目共享
`Scope(org, space, user="", agent="", session="")`，保留来源应用且文档 `project` 为空；
预览展示目标空间和数据类型。`apply` 记录确认，不签发导入令牌。任务和结果不按第三方安装分区；
断开 Harness 不等待、不取消导入，Operator 会话仍可查询任务。实际写入沿用标准 MemoryAPI PEP。
来源应用保存在 `system_metadata.source_app`。

| `action` | 请求附加字段 | 结果 |
|---|---|---|
| `options` | 无 | `source_id`、原扫描范围 `roots` 和 `types`、可选的 WorkBuddy 来源 `root_choices`、数据去向 `egress`、最近一次 `job`、授权内未知项数 `unconfirmed_count`；共享导入另返回目标 `target` 与 `profile_warning` |
| `preview` | `source_id` 和普通选择、失败重试、重新提取或未知项重导之一。普通选择传非空 `types`，WorkBuddy 可附带 `root_ids` | `plan_id`（预览失败时为 null）、计数与 `egress`；重试预览另返回 `retry_requires_confirmation`。共享导入另返回目标 |
| `apply` | `plan_id` | `job`，重复确认同一计划返回同一任务 |
| `status` | 可选 `job_id` | `job`；省略时查询当前来源最近一次任务 |

Local 和 HTTP Portal 的 `options` 返回已探测到的范围并保留可查询的 `job`，无法解析来源时
`roots`、`types` 为空。来源扫描（含 WorkBuddy 社区版项目目录）遇到读取错误或截断时，
若无法解析来源、预览的 `source_id` 不匹配，或重试、确认、出队时无法核实已选根目录和
记忆类型，按探测失败处理。范围仍匹配时继续原有校验。正常越界拒绝不计为读取错误。

探测失败或响应无效时，预览和确认返回可重试的 503 `BackendError`，确认失败不消耗计划，
可在有效期内使用原 `plan_id` 重试。出队时探测失败则将任务记为 `interrupted`。
完整扫描确认来源消失时，预览和确认仍返回 409。

Windows Local 导入目标的存储权限与路径类型检查属于接口可用性条件。存储不可用时，
`agent_connections` 仍返回接入状态和来源，`import_jobs` 返回空对象 `{}`，
`import_tasks` 返回空数组 `[]`；
`options` 仍可返回来源，`job` 为 `null`。显式 `status`、`preview` 和 `apply` 返回
403 `AgentImportStorageError`，不把权限失败当作任务不存在。核验失败不得使用原路径访问
SQLite；确认时存储准备或创建后复核失败，不创建任务或授权。无法完成任务收尾时，修复权限
并重启服务，由管理器初始化按原规则恢复遗留批次，不自动重跑。
该条件只约束 Local 导入目标，不改变固定个人 HTTP Portal、`history_import` 能力声明、
来源探测或其他导入校验错误。

WorkBuddy 的 `options.types` 支持 `fact`（长期事实与经验）、`profile`（用户画像）和 `daily_log`（记忆日志）。长期记忆文件归入 `fact`，本地画像和已识别的画像缓存仅在选择 `profile` 后读取。发现客户端的 `projects` 目录时另提供 `session_turn`，常规记忆文件授权不包含会话。

具备会话读取支持的 Codex、DSH、Hermes 和 WorkBuddy 来源可在启用经验时同时选择 `session_turn` 与 `trajectory`。工具轨迹只接受完整的工具调用和结果配对，通过同一个来源预览、授权和任务队列写入。任务结果分别报告 `created_memories` 与 `created_experiences`，前者只计普通记忆，后者只计经验。SDK Portal 不提供第三方客户端扫描、接入或历史导入。

WorkBuddy 可导入时，`root_choices` 的每项含 `id`、展示路径 `path` 和项目标记 `project`。服务端按当前来源生成候选，`source_id` 覆盖整个候选集。预览只接受当前集合中非空、不重复的 ID 列表，不接受客户端路径。省略 `root_ids` 沿用原扫描范围 `roots`，不会附加新发现的工作区。完整扫描确认候选集变化后使用旧 `source_id` 预览，或确认时已选来源失效，均返回 409。重试沿用原授权范围，不能另传 `root_ids`。

预览计划有有效期，只可用于原来源、授权与写入范围。预览不保存或变更授权。`apply` 校验
来源、数据去向和可用的私有导入目录后，保存按来源键与目标范围
分区的 Portal 授权并启动任务；该授权不覆盖 CLI 定时同步授权。启动前的冲突返回 409。
执行期间与 CLI 同步共用按来源身份选择的执行锁，防止两套账本并发抽取同一历史。每次提交前复核导入授权和目标权限。断开第三方接入不会取消导入，
Local 热重载推迟到共享 FIFO 队列完成，状态接口以 `reload_deferred` 标明待执行；待执行期间新的导入确认返回 409 `AgentImportReloadingError`，已有队列任务继续完成，只读查询不因此禁用。连接流程先校验状态响应的 `instance_nonce` 与 discovery 一致，再跳过旧运行时的连接状态并用 discovery 端口完成宿主配置。外部直接撤销项目权限仍会阻止后续写入。
共享导入目标必须已存在且活动；缺少成员记录时只为当前同组织 `USER` Operator 补充
`CONTRIBUTOR + NONE`，不授予治理权、不修改已有角色，也不创建缺失空间。普通导入、重新提取、失败重试和未知项重导都不查询、展示、保存或比较成员名单及其快照；成员变化不使导入计划失效，页面也不新增导入后通过 MCP 检索的提示。
共享输出引用使用 `data/local_sync.db`，Portal 来源以稳定命名空间独立登记，
和 CLI 共用输出引用及实际空间锁。每次提交前复核目标权限和有效授权，并在同一账本
检查其他入口的未确认操作与引用。后台复核发现来源、目标或数据去向变化时，任务置为
`changed`，上次实际导入记录仍可查询。任务还可处于 `queued`、`running`、`complete`、
`partial`、`interrupted`。任务返回 `job_id`、`install_id`、`state`、`started_at`
及条目计数 `added`、`updated`、`already_imported`、`skipped`、`failed`、`unconfirmed`、
`unprocessed`、`truncated`。

同一服务一次只执行一个导入，确认后的任务进入 FIFO。其他来源仍可预览并排队。
同一 `plan_id` 重放返回已有批次。同一来源键与目标范围已有待办时，确认其他计划优先返回
`AgentImportBusyError`（409）；热重载待执行后，所有新的确认返回
`AgentImportReloadingError`（409）。入队即创建 `queued`
批次，执行时才更新 `started_at`，进度只统计该次执行开始的账本记录。轮到任务前重新核对
来源范围和授权、目标范围、来源归属及去向。目标撤权或失效、本机来源探测失败或响应无效时，
任务置为 `interrupted`。探测确认来源消失、范围变化或复核发现去向变化时，任务置为 `changed`。
进程重启不能恢复已确认计划的内存上下文，未执行的 `queued` 批次
置为 `interrupted`，等待用户重新预览确认；运行中批次继续按账本核对。Portal 请求断开会
设置待执行热重载；服务等待共享 FIFO 队列全部清空后才关闭旧运行时，并用 `reload_deferred`
明确返回等待状态。进程退出仍沿用关闭规则，不等待热重载。

绑定当前目标范围的 `agent_connections` 状态可返回有限数量的 `import_tasks`，依次列出正在执行、
按 FIFO 排序的排队及按开始时间倒序排列的最近结束批次，序号只按当前目标计算。它不包含其他
目标的任务或进度；全部待办不受历史数量上限截断，`import_jobs` 与 `import_tasks` 来自同一次
状态快照。来源离开当前客户端目录后，列表可能不再包含该批次，仍可在原目标范围内用
原 `source_key` 和 `job_id` 调用 `status` 查询详情。

候选抽取阶段发生模型服务错误或超时，且可以确认派生记忆尚未提交时，条目计入 `failed`，用户可重新预览并确认导入。`unconfirmed` 计入写入结果无法核实的来源条目，包括因历史写入结果未知而暂停重试的选中条目。正常写入中的条目仍计入 `unprocessed`。其他符合条件的条目仍可预览和导入。

批次进度中的 `processed` 是本次计划内已有处理结果的条目数，包含失败和本批次写入结果未知的条目。`processed` 与 `unprocessed` 合计为本次计划条目数。

服务正常关闭中断运行中批次时，任务进入 `interrupted`。已提交结果、账本确认的失败和写入结果未知分别保留为对应计数，尚未开始的条目计入 `unprocessed`；关闭控制信号本身不得增加 `failed` 或来源截断数，预览与执行扫描已经确认的来源截断仍须按来源标识合并去重，内部标识不进入任务响应。账本外已存在的写入结果未知继续保留，且不因预览与执行报告同时报告而重复计数。最终条目计数以批次账本为准，`retryable` 只包含账本确认可安全重试的条目。

`retry_job_id` 仅可以引用当前来源最近一次 `partial` 或 `interrupted` 批次。重试计划使用该批次已确认的授权，只纳入该批次中仍可重试且源摘要未变化的条目。读取候选前后授权变化时返回 409，用户须重新普通预览，不能把新授权套用到旧批次。原批次未记录数据去向或数据去向已变化时，`retry_requires_confirmation` 为真，Portal 提示重新确认。新批次的 `retryable` 为已确认可重试的来源条目数，`created_memories` 为账本能确认由该批次新建的去重记忆单元数。两者独立于来源条目计数，旧记录可能没有这些字段。

`options.unconfirmed_count` 只统计该 Portal 来源和目标已授权根、类型下的 `writing` 和
`unconfirmed` 记录，不读取源正文，不依赖最近一次批次。它可能包含已无法读取的条目；账本
存储不可用时返回 `null`（不返回 `0`），前端回退展示历史批次中已知的 `job.unconfirmed`
并提示统计不可用，不直接提供未复核的重导入口。服务正在写入时不得发起第二个同来源同目标任务。

任务结束时，`job.unconfirmed_count` 保存同一授权范围当时剩余的未知项数，包含排队或运行
中断时还未轮到的历史未知项。它独立于批次的 `unconfirmed`、`unprocessed` 和 `processed`，
不参与批次进度求和。账本不可读时保存为 `null`，不阻断任务终态写入；展示刚结束的任务时以
该终态值为准，旧记录缺少此字段或值为 `null` 时沿用 `job.unconfirmed`。重新打开弹窗时使用
最新的 `options.unconfirmed_count`。

普通 `preview` 在用户选择的 `types`、`root_ids` 授权范围内，除新增、更新和明确可重试的
条目外，还把当前仍可读取的 `writing`/`unconfirmed` 来源与常规条目合并进同一冻结计划。
实际进入计划的未知项数由 `replayed_unconfirmed` 返回；`unconfirmed_changed` 只统计其中
正文已变化的数量，`unconfirmed_kinds` 只列出实际进入计划的未知项类型，
`unconfirmed_unavailable` 统计候选存在但无法纳入本次计划的未知项。只有
`replayed_unconfirmed>0` 才表示本次会重写旧结果并可能产生重复记忆；该字段不表示本次
计划是定向未知项重试。

`preview(reimport_unconfirmed=true)` 与 `types`、`root_ids`、`retry_job_id`、`reextract`
互斥，只生成未知项定向计划。默认复用已保存授权；也可由刚完成的普通预览进入并附带其
`plan_id`，此时只沿用该次普通预览已经授权的来源、类型、目标、读者快照和去向，服务须
重新扫描并生成独立定向计划，确认前不保存新授权。普通预览无论是否已包含未知项，都允许
作为这一范围来源；已经带 `reimport_only` 的定向预览和失败重试、会话重抽计划不能被再次
复用。响应设置 `reimport_unconfirmed=true`，`replayed_unconfirmed` 为实际纳入的未知项数，
`added` 和 `updated` 仅统计这些未知项，其余 changed、kinds 和 unavailable 字段口径与普通
预览相同。范围或读者变化仍返回 409；无可执行未知项时 `plan_id` 为 null。

未知项必须显式确认后才能 `apply`。执行时核对原操作、源摘要及整个待写范围。完整回执
确认了同一版本时跳过重写，任务以 `recovered` 单列已核实条目，计入 `processed`，
不计入本次 `created_memories`。回执只确认旧版、条目消失或计划不匹配时任务置为
`changed`，不放弃原操作或发起新写入。只有复核后仍未知的目标才按预览冻结的正文重导。

对于账本已提交且摘要相同的来源条目，预览会在原写入范围内核对输出。已有任一可读取输出时计入 `already_imported`，包括已遗忘或被替代的记录。已记录的输出全部确认不存在时计入 `added`。目标查询失败时计入 `failed`。确认时重新核对目标输出，待写入集合变化时任务进入 `changed`。

历史会话已处理但没有记忆输出时，`previously_without_output` 记录预览时已处理的来源条目，`without_output` 记录本次任务处理完成的来源条目。这两项与 `already_imported` 和本次有输出的 `added`、`updated` 分开。来源内容变化后，普通预览可重新纳入该条目。

`trajectory` 不可单独授权，重抽时也必须同时选择 `session_turn`。来源使用服务端探测的 `source_key`，无需事先接入。
Local 共享历史的普通记忆由 `portal-operator` 写入默认空间，`scope.user` 留空。仅轨迹输入和对应回执需要补充认证主体，最终经验按 `org + space` 共享。

对支持 `session_turn` 的来源，`reextract="without_output"` 预览内容未变且此前没有输出的已处理对话。`reextract="with_output"` 仅预览仍有完整有效输出的已处理对话。两种模式沿用冻结计划、授权和数据去向复核，始终暂缓写入结果未知的条目。新抽取无输出时保留旧记忆引用。普通预览的 `processed_sessions_with_output` 供 Portal 展示重抽入口，实际重抽预览会复核输出状态。Portal 的普通导入、两类重抽和失败重试都先展示预览，用户再次确认后才以该预览的 `plan_id` 提交；目标和出站目的地相同也不自动提交。改选、切换动作或返回选择撤销页面确认，服务端计划和任务不受影响。

### 项目共享记忆能力与 Local 双 Scope 召回

`MemoryAPI.supports_project_shared_memory()` 是非抽象能力查询，默认 `False`。装配器仅在文档写入
开启且 Markdown 与 ShadowIndex **两个端口都声明** `StoreCapability.PROJECT_SHARED_MEMORY` 时返回
`True`；仅一端声明或未开启文档写入保持原私人召回。能力只声明项目空间文档的导入与查询语义，
不授予权限，不用于普通共享历史导入之外的其他入口。

受信的 Local Work/Code Hook 可通过请求头 `X-Jiuwen-Project-Shared-Memory: 1` 对同一
`POST /v1/search` 做双 Scope 召回。服务端同时核对回环接入、能力开关、已连接 Jiuwenswarm
安装、凭据主体、项目及当前身份；不符合时只执行原私人 Scope 搜索，浏览器和聊天 Agent 不能
用请求头获取其他范围。双查保留原私人 Scope 和原过滤条件，另查共享
`Scope(org, space, user="", agent="", session="")`；共享查询将文档 `project` 过滤条件显式改为
空串，其余过滤保留，不能静默放宽私人查询。两路沿用原鉴权，结果按私人、共享名次轮取并按
`unit_id` 去重，截断到 `top_k`，不比较跨 Scope 分数。普通异常直接传播；单路权限拒绝且另一路
成功时使用成功结果，私人路被拒并回退共享结果须告警，双路被拒保留私人错误。Local HTTP 双查
使用独立的两路并发容量，容量不足返回 `429`，不串行重试。Hook 与 Adapter 遵循同一规则；
显式共享召回关闭或未声明能力时不发出第二路查询，保持原排序和去重。请求已绑定 collective
坐标时保持原本的单 Scope 路径，不申请双查容量。

同一 HTTP 服务一次只执行一个导入任务；不同来源或目标范围可继续预览并确认排队，同一来源
与目标范围的重复确认返回 HTTP 409 和 `AgentImportBusyError`。断开 Harness 不等待导入。对已创建批次的
重复 `apply` 返回已有任务。未选中的来源类型不参与预览问题统计。

Hermes 的 `roots` 可以包含同一 profile 下的 `memories/` 和单独的 `state.db` 文件。只有发现该 profile 的会话数据库时，`types` 才包含 `session_turn`，用户需显式选择此类型后才会读取会话。

管理操作超过总时限时，服务回收工作进程并解除 `busy`，返回 `worker_timeout`。客户端可重新扫描以确认批量操作中各项的状态。工作进程异常退出时返回 `worker_failed`。CLI 管理链接保存的客户端目录设置不可用时返回 `operator_homes_unavailable`，重新运行 `jiuwen-memory portal` 可刷新设置。

HTTP 模式的 MCP 桥使用单独的回环入口 `POST /portal/agent-mcp/{status,add,search,submit_experience}`，目标地址是当前实例的 IPv4 或 IPv6 回环 IP 与监听端口。入口按当前 HTTP 实例核对安装令牌。`status` 验证令牌可用，`add` 接收 `content`，`search` 接收 `query`。读写使用该实例的固定个人主体，并经过已有 MemoryAPI 授权。浏览器管理凭据与安装令牌分别签发。

Local 和固定个人 HTTP 的 MCP 工具 `agent_memory_submit_experience` 接收非空 `prompt`、`answer` 和 1 到 64 项已执行的 `steps`。每项包含工具名 `tool`、结果 `result`，可附字符串 `input` 与布尔值 `error`。调用方不得指定来源、写入范围或系统元数据。Local 桥绑定安装范围后走 add，HTTP 使用 submit_experience 按安装令牌和宿主个人范围提交。远程连续性工具集保持不变。

首次提交可附 `retrieved` 数组，最多 64 条。每项仅含 `id`（对应经验结果的 `unit_id`）和 `ref`（对应 `system_metadata.usage_ref`）。调用方只回传当前任务检索到的条目。MCP 桥核对当前连接最近返回的引用，按条目 ID 保留首次引用。引用进入轨迹正文，不计入工具步骤和轨迹去重标识。省略或空数组均兼容旧请求，已完成的轨迹不因追加引用而重新处理。

需要评价验证命令时，`input` 提供工具的原始调用参数，`result` 提供含退出状态的原始结果。缺少命令或退出状态的步骤仍可提交，但不能凭此确认任务成功。调用方不能在步骤中直接指定 `command_result` 或评价结论。

Local 的 `/local/hook/capture` 可附同格式的 `steps`，仅在 `capture=all` 的普通对话首次提交成功后尝试抽取，任务绑定、重放及缺少工具证据的对话不触发。经验抽取失败只记错误类型，不回滚普通对话。

`add` 由服务端将已认证安装记录的宿主标识（如 `codex`、`dsh`）写入 `system_metadata.source_app`。请求体只允许正文。个人记忆的 `scope.agent` 与 `system_metadata.agent_label` 保持各自语义，可留空。已有 `source_app=mcp` 的记录保留原值。

桥接检查失败时采用 `connect_failed:<host>:<原因>`。原因包括目标 Python 环境缺少 SDK（`mcp_missing`）、验证方环境缺少 SDK（`mcp_verifier_missing`）、解释器无法启动（`mcp_start_failed`）、本机服务无法启动（`mcp_service_failed`）、超时（`mcp_timeout`）、握手或读写工具列表异常（`mcp_handshake_failed`）以及客户端配置与安装记录不匹配（`mcp_config_changed`）。

经验接口只接受 Portal 浏览器会话。宿主签发链接时绑定经验空间，显式提供的空间名最多 128 个字符，校验后去除首尾空白。组织取自认证身份，浏览器请求不能指定 Scope。
未绑定经验空间时，经验列表、详情和评价均返回 404。SDK 宿主可在 Portal 句柄的
`launch_url` 上传入 `experience_space`，Swarm Provider 会使用当前启用的经验空间。

页面从 `MemoryUnit.segments` 拼接正文，时间取 `temporal.t_ingest`。HTTP
`write_target` 由宿主提供，与认证身份合成完整写入范围，随会话绑定。独立访问可以
选择 Agent，组织和用户取自认证身份。新增、纠正、遗忘继续由原 `MemoryAPI` 执行写入鉴权；
浏览器纠正使用 SUPERSEDE，遗忘使用 FORGET。两种操作都要求目标仍有效，否则返回 409。
文档写入和索引仍使用原链路。
启用文件监听时，普通文件同步会保留纠正历史和遗忘状态。

记忆摘要的页面读取和编辑接口只接受 Portal 会话，目标由认证身份的组织、空间和用户决定。共享 Portal 中的摘要绑定打开页面的实例。读取和保存分别经 `read_md_file` 的整文档选项和 `edit_md_file` 的版本化替换，由内核重新检查本人权限。保存沿用 Dreaming 的并发检查，保留增量游标。

Portal 的「更新摘要」复用 `/v1/evolve` 和 `/v1/job_status`。浏览器发起时传空对象，
由页面会话的认证身份确定目标，只提交一次本人画像巩固。查询只接收 `job_id`，并仅返回
本人在原实例的画像任务状态。

HTTP Provider 通过只读的 `POST /v1/profile-summary-prefetch` 预取摘要。它使用普通 HTTP 认证，接收空 JSON 对象，按认证主体的组织、空间和用户读取本人正文，返回 `{"body": "..."}` 并禁用响应缓存。该请求不启动画像生成或登记；缺少摘要时正文为空。页面编辑仍走原有 Portal 入口。

隐私保护文档模式下，个人和团队的文本 `add`、`batch_add`、文本 `submit_ingest`
以及 `edit_md_file` 沿用既有认证及授权。受控编辑定位后检查完整受影响块；受保护
正文的 `update`、`batch_update` 和 `evolve` 修改同步提交文件、索引和保护修订。
`delete` 和 `delete_space` 在删除确认后撤销私有引用。普通 `read_md_file` 只返回
当前授权 Scope 的可见条目，受保护文件与快照不一致时拒绝读取；`get` 和 `search`
继续读取已提交的索引版本。视频派生文字、经验、技能和整文档摘要保留各自格式并保护文本。
`get_agent_artifact(context, kind, name, security=...)` 只返回经校验的脱敏
`(MemoryUnit, 文档修订)`。`summary` 接受个人画像或长期摘要文件名，`skill` 接受技能名。
没有可用的受保护快照时返回 `None`，认证、权限或清单校验失败时拒绝读取。
Agent 专用原文读取入口均显式传入 `security`、当前 `revision` 和非空 `levels: frozenset[str]`。
`read_agent_original(unit_id, scope, ...)` 使用普通 get 的资源判权和 `privacy_revision`。
`read_agent_summary(context, filename, ...)` 只接受个人画像或长期摘要的整文档修订。
`read_agent_skill(name, scope, ...)` 只读配置技能库中的规范技能名，修订为当前脱敏正文的
UTF-8 SHA-256。三者仅返回授权正文，未装配授权时拒绝。人类查看沿用独立用户访问控制，
见 [S10](S10-security.md#隐私保护与用户访问控制)。

`api.credential_slots(unit_id, scope, revision=..., security=...)` 只在装配执行端时可用。
核对认证本人、个人 Scope、当前可读记忆、ACTIVE 状态和隐私修订后，返回该正文中
可申请使用的 S3 片段序号元组。按占位符出现顺序从 0 编号，不解密片段，不构成使用授权。

`await api.use_credential(ticket, security=...)` 是单独的进程内执行入口，返回 `None`。
可信宿主通过 `assemble_server_runtime(claim_credential=...)` 绑定一次性消费端口。
领取结果 `CredentialUse` 包含 Scope、记忆 ID、隐私修订、S3 凭据片段序号、可选的
S2 邮箱片段序号和可信异步执行器。调用者不能传入执行器、地址或片段选择器。
未装配、非本人、委托、授权失效或记录不匹配均拒绝。此接口不注册成 HTTP、MCP 或模型工具。

SDK 插件默认启动本地页面服务，`portal.enabled` 可关闭它。`portal.port=0` 时自动分配
端口。重复初始化会复用原实例和监听。端口冲突时，记忆实例继续运行，`portal_status`
报告页面不可用，显式打开页面时会重试。HTTP 模式使用原服务端口。两种模式都通过
`open_portal()` 为每次打开取得一次性链接。SDK 页面句柄只关闭自己的网络资源，
Runtime 仍由宿主负责关闭。
宿主可在初始化前读取 `portal_status["supported"]` 来决定是否显示入口。
SDK 模式的 `available` 表示页面监听已启动。共享页面的状态读取会检查页面进程是否
可响应，并返回实际的页面地址。HTTP 模式在首次请求链接前为 `False`，
之后反映取链接是否成功。HTTP 初始化沿用 `/healthz` 探活，在调用 `await open_portal()`
时签发链接。`portal_url` 仅提供 SDK 本地链接。

`portal.language` 指定 Provider 打开的新链接的首屏语言，SDK 和 HTTP 模式均适用。
`en` 表示英文，`zh-CN` 和 `zh` 表示简体中文，省略或留空时使用简体中文。共用
同一个 Portal 的 Provider 可以各自设置启动语言。页面内切换即时生效，刷新时沿用
当前页的语言。

在同一台 macOS、Linux 或 Windows 机器上，使用同一个固定本地 Markdown 目录和 SQLite
索引的 SDK 文档实例在同一系统账号下自动共用 Portal。两个存储位置均须为绝对路径，
Windows 上还须位于本地 NTFS。实例须通过文档数据面读取该索引。macOS 和 Windows
以磁盘上的实际路径识别文档库。KV 模式
和未满足共享条件的 SDK 实例各自提供本地页面。`portal.instance_id` 适用于共享实例，
可省略，默认使用 `default`。在同一文档目录内同时启动的共享实例必须使用不同 ID。
ID 被占用时，SDK 记忆实例仍可启动，`portal_status["reason"]` 报告冲突，该实例无法
接入共享页面。浏览器会话绑定记忆库、可信身份和可选的记忆写入范围，使用
`X-Memory-Portal-Session` 请求头。
从普通 SDK 实例打开的页面，记忆请求优先交给该实例。该实例退出后，连接失败或在执行业务前
拒绝会话身份的备选实例可以跳过。已经发送且结果未知的请求不得重放。`read_config({})`
校验在线实例的当前身份，返回可访问的实例列表和默认选中项。读取具体配置、测试连接、保存和重试
明确指定 `instance_id`，未运行或身份不匹配返回 404，
选中实例仍执行配置权限校验。页面服务意外退出后，下次 `open_portal()` 恢复监听和在线
实例列表并取得新链接。复用 iframe 时应传入完整的新链接，含用于触发页面加载的查询参数
与一次性授权片段。共享实例的 `shutdown()` 会等已取消的初始化收尾。Runtime 成功关闭
后释放 ID，失败时报告异常并保留 ID。独立 SDK 页面和 HTTP 的配置接口沿用原请求格式。
SDK 接续模式下，共用一个 Runtime 的 Provider 使用同一个 ID，实例列表只返回一次。
每次请求继续校验签发会话的 Provider，来源注销后返回 401。未满足文档库共享条件时，
接续模式在同一进程内按 Runtime 复用页面，见 S11。

身份复用既有认证或本地会话，浏览器不能声明 actor 或角色，也不能指定列表或检索的授权范围。本机部署的 Host、
同源检查和会话规则见 S10；Prompt 管理、通用模型依赖追踪和宿主重启不属于 Portal 能力。

## Runtime 关闭契约

`MemoryRuntime.close(*, wait: bool = True)` 幂等。关闭时先停止看门狗和新调度/摄入，
在飞任务收尾之后才释放 dreaming leader 锁、回收 Runtime 自有循环线程，再释放影子索引及安全依赖。
`wait=True` 等待上述流程完成；`wait=False` 安排后台收尾，已进入的同步调用和必要的归档
收尾仍可能继续执行，后续可再次调用 `close(wait=True)` 等待全部完成。关闭后不允许重新
启动 Runtime。不得在 Runtime 自有循环线程或调度器所属循环内阻塞等待自身关闭。
异步调度器的详细关闭契约见 S03。Runtime 持有者在宿主退出前调用 `close(wait=True)`，包括
启动或传输失败的路径。通过 `assemble()` 取得的 API 也可调用 `close()`，委托其所属 Runtime
完成同样的收尾。
普通装配通过上下文收集插件的关闭回调，包括延迟创建的实例。Anthropic 模型在
Runtime 关闭时停止接受新请求，最后一个在途调用结束后回收专属事件循环线程。

关闭前先校验是否会等待所属工作线程自身；校验失败不启动收尾。资源清理按步骤隔离异常：
一个步骤失败不跳过其他安全的停止动作。无法确认看门狗、摄入或调度任务停止时，保留
leader 锁与存储；确认停止后，锁释放失败不阻断存储清理。影子索引获取或关闭失败不得
静默忽略。`wait=True` 等待本次安全清理尝试结束后报告失败，多项失败通过 ExceptionGroup
汇总；先 False 后 True 同样可获知后台异常，重复关闭不重复执行清理。自有循环停止请求
失败时，不继续阻塞等待其线程退出，也不宣称循环已关闭。

## SDK 运行日志接管

```python
def assemble(
    policies: dict[str, str] | None = None,
    kv: KVStore | None = None,
    config: Config | Mapping[str, Any] | None = None,
    *,
    log_handler: logging.Handler | None = None,
) -> MemoryAPI: ...

def assemble_runtime(
    policies: dict[str, str] | None = None,
    kv: KVStore | None = None,
    config: Config | Mapping[str, Any] | None = None,
    *,
    log_handler: logging.Handler | None = None,
    consolidation_ready: Callable[[Scope], Awaitable[bool]] | None = None,
) -> MemoryRuntime: ...
```

`assemble_runtime` 和 `assemble_managed_runtime` 在创建时接受可选的画像就绪回调 `consolidation_ready`。周期任务按用户查询该回调，未提供时默认就绪。装配内部统一解析文档根、画像周期和常驻调度器的默认配置。

`log_handler` 接收业务提供的标准日志处理器（`logging.Handler`）。处理器由业务创建和关闭，
SDK 负责把脱敏后的日志记录交给它。业务先等待使用该处理器的 Runtime 全部关闭，再关闭处理器
及其日志流。`globals.log_output` 决定日志输出到哪里：

| 配置值 | 输出方式 |
|---|---|
| `builtin` | SDK 打印到终端的标准错误输出（`stderr`）；配置了 `log_file` 时，也追加写入该文件，编码为 UTF-8 |
| `business` | 只交给业务处理器，不创建 SDK 自己的终端和文件输出 |
| `both` | 同时交给业务处理器，并使用 SDK 自己的终端和可选文件输出 |

首次初始化日志时，没配置 `log_output` 就使用 `builtin`，传入业务处理器也不会自动启用它。
要让业务处理器接收日志，需要明确选择 `business` 或 `both`；选择这两种模式却没有提供
处理器，会抛出 `ValidationError`。

同一个 Python 进程中的 SDK 实例共用日志设置，首次日志初始化成功后就不再更换：

- 后续创建实例时，没指定的日志项沿用已有值，也可以不再传 `log_handler`。
- 再次传入相同设置和同一个处理器对象，不会重复添加输出。
- 传入不同设置或另一个处理器对象，会抛出 `ValidationError`，已有设置不变。
- 日志设置完成后，即使接下来的模型或存储初始化失败，这套设置也会保留。
- 关闭某个实例不会清除日志设置，也不会关闭业务处理器。不支持在运行中切换配置。

业务处理器已有格式化器（`Formatter`）时，SDK 保留它；没有时，SDK 根据 `log_format` 和
`log_datefmt` 设置格式。处理器原有的日志级别限制和过滤条件继续生效。

SDK 管理的输出先按 `globals.log_level` 过滤，再检查各处理器的级别和过滤条件。
子日志器单独设置的较低级别不能绕过 SDK 门槛，业务处理器的级别也不会被 SDK 覆盖。

通过 `globals.log_filters.business` 和 `globals.log_filters.builtin`，可以分别为业务输出、
SDK 内置输出设置正文正则过滤。默认不过滤；配置的正则、日志级别和处理器自有 Filter 都
必须允许，该记录才会输出。规则只匹配脱敏后、填入参数的正文，不包括格式前缀和另附的
异常堆栈，不修改原来的正文或样式。业务修改记录不会改变内置输出依据的匹配内容。

规则也属于进程共享设置，按 `business/builtin` 下的 `include/exclude` 分别继承和比较：
省略的规则沿用已有值；显式相同字符串可复用；不同字符串（即使含义相近）或用 `null`
清除已有规则会报冲突。没有已有规则时，`null` 表示不限制。完整配置和错误语义见
[S08 正则过滤](S08-config.md#两路独立的正文正则过滤)。

为了让两边的输出互不影响，SDK 为每个输出准备单独的日志记录（`LogRecord`），并按以下
规则复制记录中的数据：

- 映射类型（`Mapping`，包括 `ChainMap`）复制为普通 `dict`，`list` 子类复制为普通 `list`。
- `UserList`、`deque`、`tuple`、`set`、`frozenset`、`bytearray` 也会复制，嵌套的标准容器
  按同样规则继续复制。
- 其他自定义业务对象和异常信息 `exc_info` 不作深拷贝，两边的记录仍引用原对象。

SDK 接管从 `agent_memory` 和 `jiuwen_memory` 两个日志命名空间传播到分发器的运行日志，
保留原名称、源码位置和脱敏规则。业务进程的全局日志器（Python root logger）和第三方库
继续使用各自的配置。Trace 的专用文件输出边界见 [S07](S07-common.md#普通运行日志)。

如果应用此前手工给 SDK 日志器添加过处理器，SDK 会保留它们。因此，`business` 模式也不会
关闭那些已有输出。不要把同一个处理器既手工添加到 SDK 日志器，又通过 `log_handler`
传入，否则同一条日志会输出两次。
安装日志分发器及失败回滚时，不得因 SDK 调整处理器列表而让正在输出的记录重复调用
原有处理器，或跳过后续处理器。初始化前已经产生的记录仍不要求补发给 SDK 输出。

SDK 分发器处理记录期间，同一线程产生的嵌套 SDK 记录会跳过该分发器的全部输出，
包括业务处理器、内置终端和文件；不改为只走内置输出。该保护不控制应用自行挂接的处理器
或第三方日志。

业务处理器抛出的普通异常不会中断 SDK 操作；双路模式下，SDK 自己的输出仍会继续。SDK 会
直接向 `stderr` 写入故障提示，只保留处理器类名、异常类型、文件、行号和函数位置，
不包含日志正文、异常消息或源码内容。正则匹配、准备匹配正文时抛出的普通异常同样
按输出隔离；未配置规则的输出不需要为匹配提前生成正文。故障提示直接写入 `stderr`，
不受正文正则过滤。

SDK 自建的终端和文件处理器格式化或写入失败时，各自跳过该次输出。
默认向 `stderr` 报告上述故障提示，省略原始日志模板和参数；应用设置
`logging.raiseExceptions=False` 时静默处理。

首次装配时，SDK 对以下外部 `StreamHandler`（含 `FileHandler`）的标准库默认错误回显做保护：
已经挂在 `agent_memory` 或 `jiuwen_memory` 根日志器上的处理器，以及通过 `log_handler`
启用的业务处理器。它们处理这两个命名空间的记录时，跳过标准库的错误报文和参数转储。
共享同一处理器的其他命名空间仍按原方式报错。业务自定义的 `handleError` 和装配后新挂接
的处理器由应用负责。处理器对象、过滤器和关闭责任保持原有约定。

脱敏本身抛出普通异常时，不能确认记录已安全处理，因此丢弃整条记录，不交给 SDK 管理的任何输出。
SDK 只向 `stderr` 写安全故障提示，不让日志异常中断调用；源日志器上的脱敏 Filter 和
SDK 分发器都遵守此约定。后续正常记录仍可继续输出。

日志初始化失败后，若恢复业务 Handler 的 Formatter 也抛出普通异常，SDK 报告安全诊断，
仍向调用方抛出最初的初始化异常。诊断输出自身失败时停止报告，不覆盖原始异常。

接管从日志初始化成功后生效。此前导入模块、注册插件时已经产生的日志，不会补发给业务
处理器；本次不改变插件注册顺序。

`assemble_managed_runtime()`、`assemble_managed_server_runtime()` 和
`assemble_server_runtime()` 沿用进程内已有的 SDK 日志设置。业务处理器通过
`assemble()` 或 `assemble_runtime()` 注册。如果从托管或 Server 入口首次初始化日志，
选择 `business` 或 `both` 会因缺少业务处理器抛出 `ValidationError`。

方案选择见 [F09](../features/api/F09-sdk-runtime-logging.md)，配置字段见
[S08](S08-config.md#sdk-运行日志配置)。

## 本地个人对话的显式遗忘

非委托用户通过 `add` 或 `batch_add` 写入本人作用域内带 user / assistant 角色的个人文本时，
`infer=true` 在支持动作的事实抽取中识别遗忘，`infer=false` 在已有的 LLM 分类中识别遗忘。
普通写入无需额外的识别请求。只有用户明确要求遗忘时才查找目标。
写入需 WRITE，候选读取需 READ，命中后按具体 ID 执行 `delete(FORGET)` 的 DELETE 鉴权和审计。
API 只为本人绑定当前 Scope 的授权读取和删除回调，委托控制层编排遗忘，不调用构建算子。
补充检索携带通道错误时以 `BackendError` 终止该次遗忘，检索抛出的异常沿用原类型。
提交前目标发生变化返回 `ConflictError`，不支持原子提交的后端返回 `UnsupportedCapabilityError`。
指令成功返回空单元列表，目标为空也可重放。授权拒绝或解析失败沿用写入错误及批量回执。
启用直写动作识别的完整来源若遇模型失败、响应不可解析或缺少对应的有效分类和动作，
该来源返回错误且不写入原文。普通 LLM 合批抽取部分失败时，失败子批中参与动作识别的
来源同样逐项返回错误且不写入原文。成功子批按原有写入策略处理，合法空数组表示没有事实。
遗忘成功后，命中条目的首次来源和去重判为重复的近期原文退出后续抽取上下文，
保留同源的其他独立记忆。删除已提交但清理失败时报告写入错误。再次提交遗忘请求
或下次读取抽取上下文时，按已提交目标补偿清理，不重复删除已遗忘记忆。
写入路径未声明完整能力时沿用原流程。已启用的能力缺少必需操作时显式报错。
助手只能确认，去掉确认片段后仍有独立内容的，按原写入方式处理。
未启用相应语义能力的写入路径（含关键词抽取回退）保持原写入语义，调用方可直接传 `DeleteSelector` 执行遗忘。

## 批量写入的调用级开关

`add` / `batch_add` 的 `system_metadata` 接受 `merge_extract`（bool 或 `"true"`/`"false"`），
用于单次调用关闭合并抽取。它是写入边界参数，不进入 `MemoryUnit`：API 层剥离后传给
`MemoryCommandService`，与部署级 `deployment.merge_extract` 取逻辑与；非法值抛
`ValidationError`。`batch_add` 的开关按批生效（同批条目共享该值）。

## Metadata 公共 API 契约

文档模式中，已验证的安装桥与授权同步可为单次 `add` 绑定内部来源。API 完成上下文、
保留字段、路由与写权限检查后才传递分类意图。外部 `system_metadata` 禁止写入
`_direct_kind`、`memory_class`、`is_credential` 和作者字段。`source_app`、来源键、
同步摘要和操作 ID 都不能触发分类。公开参数及回执结构保持不变。

接入来源标记约定：`system_metadata.source_app` 是展示与筛选标签，不是可信身份或授权
依据。Local connector 写入 `source_app=<host>`；continuity 单条和批量写入从已认证
connector 补充该字段。接入装配和宿主适配器必须显式提供 `source_app`；本地 MCP
桥从安装记录取得 host，本地 hook 从当前安装策略取得 host。普通 `add` / `batch_add`
不按 Agent ID 格式推断来源。Portal
list/get/search 对历史记录按 `source_app -> continuity_connector -> author_agent ->
author_principal` 解析并在授权快照中补入来源；不要求当前 connector 登记仍存在，
不符合安装身份格式的值保持未标注，不猜测来源。`agent_label` 仍仅为适配器配置的显示
标识，与来源应用独立。


`add` / `add_async` / `batch_add` 以及 `BatchWriteItem` 分别接收
`system_metadata` 和 `user_metadata`，不再接收混合 `metadata`。`MemoryPatch` 对两个
dict 分别做 merge-update。用户过滤的规范路径为 `user_metadata.<key>`；裸自定义
字段仅在规范化边界作为该路径的兼容写法，`metadata.<key>` 拒绝。

群体记忆的内核字段（作者标记、判定命中的类别名、判定标签键）全部落 `system_metadata`：
它们由内核写入、内核解释并参与判定与检索谓词，谓词路径为 `system_metadata.<key>`。
`system_metadata` 同时是对外入参，因此写入与改写入口拒绝调用方占用这些键
（`KERNEL_SYSTEM_METADATA_KEYS` 与判定表解析出的标签键集合），见 F07「写入边界校验」。

## HTTP / CLI 与协议适配契约

HTTP 是 `MemoryAPI` 的远程传输封装，不定义第二套业务接口。当前
`MemoryAPI.__abstractmethods__` 的 48 个公开方法全部按以下规则暴露：

```text
POST /v1/<MemoryAPI 方法名>
  -> JSON 字段按同名参数反序列化
  -> 注入认证产生的 security
  -> 调用同名 MemoryAPI 方法
  -> 原返回值递归序列化为 JSON
```

除 `security` 外，请求体字段名、嵌套层级、必填/可选关系和默认值均直接取对应
`MemoryAPI` 签名。`Scope` 使用 `org` / `space` / `user` / `agent` / `session` 原字段，
`Context`、`MemoryPatch`、`DeleteSelector`、`Grant`、`SpaceSpec` 等数据类按原字段嵌套；
枚举使用枚举值字符串，`datetime` 使用 ISO 8601 字符串，`None` 使用 JSON `null`。
省略可选字段时由 `MemoryAPI` 自身的默认值生效。未知字段和数据类内部未知字段均返回
400，不接受 `target`、`item_id`、`k`、`hard`、`modality` 等 HTTP 兼容别名。

`security` 是唯一不从请求体读取的 API 参数。HTTP 从凭据建立认证上下文，并把可信的
`RequestSecurityContext` 以 `security=` 注入同名方法；请求体中的 `security`、`actor`、
`actor_*`、`identity`、`acting_user`、`principal` 和 `authenticated_user` 必须拒绝。
启动器默认使用 `required` 模式；未装配生产认证运行时则 fail-closed 返回 503，不得使用空
Scope 或请求体身份回退。HTTP 认证模式按 `--auth-mode`、`JIUWEN_MEMORY_HTTP_AUTH_MODE`、
`required` 的优先级选择。显式 `dev` 只用于隔离功能测试：未配置身份映射时，服务端
忽略凭据并生成固定具名 USER 身份，ROOT 须由可信认证器配置显式启用；配置 `http.dev_identities` 后，使用 Bearer 或 X-API-Key
选择服务端预设的 actor 与 role，缺失或未知标识返回 401，不回退到默认身份。
两种模式都经受控入口生成 `RequestSecurityContext`，仍执行 `MemoryAPI` 授权；
不能把配置的 role 等同于绕过空间权限。配置位置、字段约束与启动示例统一见
[Config 指南](../zh/API文档/config.md#33-http-开发测试配置多个身份)。
DEV 与身份映射模式均使用同一 Authorizer 判权，不注入 allow_all PermissionManager。
具名 ADMIN/ROOT 按安全域角色与目标动作判权，ADMIN 不自动取得空间内容权限。
dev 只能绑定 loopback，没有环境变量旁路，不得成为默认值或生产降级路径。

同步与异步只保留 Python 调用方式的差异。普通 `def` 方法直接调用；`add_async`、
`batch_add_async` 按原生协程语义执行 `await`，完成后直接序列化各自的
`list[MemoryUnit]` 与 `BatchWriteResult`。HTTP 不因 `async def` 自动返回 202、创建
另一套 job ID 或增加轮询协议。`evolve` 返回任务 ID、`submit_ingest` 返回
`IngestSubmission`，是这两个 API 方法本身的返回契约，与 HTTP 或协程无关。

成功响应统一使用 HTTP 200，`None` 序列化为 JSON `null`，不增加 `{ok, op, result}`
包装，也不向数据类对象插入 `request_id`；错误响应按 HTTP 状态码返回
`{error, message, request_id, retryable}`。返回数据类递归保留其字段，枚举、时间、
集合分别转换为 JSON 字符串、ISO 8601 字符串和数组。

`add`、`add_async`、`batch_add`、`batch_add_async` 请求级 `system_metadata.coords`
是普通元数据注解之外的明确例外：JSON 对象按 `dict[str, str]` 单独校验，允许 `{}`，
不接受 `null`、数组或非字符串键值；其余元数据仍遵守 `MetadataValueType`。
适配层保持字段原位置，归属判定、身份限制与是否落盘均由 API 决定。批量逐项携带该键仍拒绝，
不扩展 `user_metadata`、`MemoryPatch` 或 `check_write`。检索的对应字段仍在
`Context.extensions.coords`。请求示例与使用前提见
[写入归属坐标](../zh/安装指导/SDK部署.md#写入归属坐标-coords)。
此规则修复已有运行时契约的传输误拦截，不代表任意未声明的扩展都被允许。

HTTP 与 CLI 共用 `jiuwen_memory_entry/core/api_contract.py` 的 JSON 契约和同名调用逻辑，
不再经过 legacy `DispatchRequest` / shared handler。CLI 的 48 个命令与参数直接从
`MemoryAPI` 签名生成：方法名原样作为命令，参数原样作为 `--<parameter_name>`，
对象使用同字段 JSON；不保留 `--tenant`、`--item-id`、`--k` 等历史转换。
本地模式直接调用 API，远程模式原样发送 HTTP 请求并读取原 JSON 返回值；`text` /
`table` / `quiet` 只负责展示，不改变返回契约——错误体在任意输出模式下都完整可见
（quiet 不吞错误详情），退出码由真实结果决定（2xx 为 0；HTTP 2xx 但响应体非合法
JSON 属协议层故障，按 502 处理、退出码非零）。MCP 工具的参数模型收紧为
`extra=forbid`，契约外字段与 HTTP/CLI 同口径报错，不再静默忽略（见 F07）。

本地 CLI 的 `security` 同样由认证器与受控入口产生，不从业务参数推导 actor。
默认 `required` 未注入认证器时返回 503；显式 `--auth-mode dev` 才使用固定
`local/developer` 测试身份，并使用上述临时 DEV permission 兼容层。远程 CLI 发送 Bearer 凭据，
认证模式由 HTTP 服务端决定。单次本地调用结束后清理上下文，命令结束后关闭 runtime。
`healthz` 和逐行执行 NDJSON 的 `batch` 是 CLI 辅助命令，不属于 MemoryAPI 方法集，
后者不等于 API `batch_add`，也不增加事务语义。
MCP 与 HTTP/CLI 共用 api_contract.invoke_api，不再经过 legacy dispatch；其他旧调用方
暂留 legacy_request_adapter。MCP 两种传输均默认 required，只有显式
JIUWEN_MEMORY_MCP_AUTH_MODE=dev 才启用固定 DEV 及临时 permission 兼容层。
生产认证从 memory_api.security 装配完整 Runtime；未配置认证时逐请求 fail-closed。
MCP 在工作线程内认证并注入 security，payload 不能覆盖身份。PR2 必须统一接管上游
多身份 HTTP、旧空间/成员权限与作者归属链路，不能另建一条平行授权通道。

### JiuwenSwarm 的 Work 工具项目参数

宿主可在构造 `AgentMemoryMemoryProvider` 时通过 `tool_default_project` 指定 Work 工具的缺省项目。空串关闭注入；非空值须为无首尾空白的单个目录名，禁止点目录、路径分隔符及 NUL。
Provider 只给声明可选 `project` 的工具补值，并同步参数说明。传入的非空项目优先。
声明 `md_filename` 的文档工具显式传入 `project=""` 仍表示根目录。
未配置缺省项目时保留独立调用语义。Code、Team 的绑定规则及 Memory API 请求格式不变。

### JiuwenSwarm EE 的 Work 自动预取

Work 适配器通过 HTTP 发起前台自动预取的主检索时，若调用方省略 `top_k`、传入
`None` 或整数 `0`，适配器向 `POST /v1/search` 发送整数 `top_k: 5`，并仅为这次请求添加
`X-Jiuwen-Memory-Recall-Policy: jiuwenswarm.work.prefetch.default.v1`。
调用方显式指定正整数（包括 `5`）时沿用原有取值和上限，不发送此头。
主动搜索、画像补召、项目补召、Code、Team 和接续检索也不携带该标记。
客户端默认不支持此策略。项目共享检索优先保留原有范围。策略调用失败按该路预取失败处理，
不回退到普通检索重新发请求。

EE 入口仅在完成认证、请求头中该字段恰好出现一次且值精确匹配、请求体的
`top_k` 为 JSON 整数 `5` 时，将此次检索的条数上限替换为
[Work 预取配置](S08-config.md#jiuwenswarm-ee-的-work-预取配置)。
缺失、重复、合并或未知的标记，以及 `top_k` 缺失、类型不符或取值不同的请求，
均按原协议处理，保留原有默认值与参数校验。通用 HTTP 入口忽略该标记。

标记只表达使用场景默认值的意图，不授予权限。查询范围、过滤条件、披露级别、
授权检查和响应格式保持不变。该约定不扩展 `MemoryAPI.search` 或 JSON 请求字段。

### HTTP 错误响应与请求关联

HTTP edge 将成功或失败响应统一写入 JSON；错误响应固定包含：

```json
{
  "error": "ValidationError",
  "message": "safe public message",
  "request_id": "server-generated-id",
  "retryable": false
}
```

`error` 保留异常类名以兼容既有客户端；`message` 是受控的对外文案，400/策略类错误
经过 `safe_error_message()` 脱敏，其余错误使用固定泛化文案。HTTP 不返回 traceback，
也不得在响应中暴露 Authorization、token、API key、密码或 URL 凭据。

| 异常或场景 | HTTP | `retryable` | 对外 `message` |
|---|---:|---:|---|
| `ValidationError` / 字段非法 | 400 | `false` | 脱敏后的字段级原因 |
| `UnsupportedCapabilityError` | 400 | `false` | 脱敏后的能力不支持原因 |
| `PolicyError` | 400 | `false` | 脱敏后的策略错误信息 |
| `LockTimeoutError` | 400 | `true` | `Timed out waiting for the memory write lock.` |
| 缺失或非法凭据 | 401 | `false` | `authentication failed` |
| `PermissionDeniedError` | 403 | `false` | `permission denied` |
| `NotFoundError` / 未知路径或 verb | 404 | `false` | `resource not found` |
| 未支持的 HTTP 方法 | 405 | `false` | `method not allowed` |
| `ConflictError` | 409 | `false` | `resource conflict` |
| `PartialFailureError` | 409 | `false` | 脱敏后的失败原因，并保留 `completed` / `failed` / `retry_action` |
| `RateLimitedError` | 429 | `true` | `too many requests` |
| OpenAI SDK `RateLimitError`（上游模型或向量服务限流） | 429 | `true` | `too many requests` |
| `BackendError` / `HealthCheckError` | 503 | `true` | `service temporarily unavailable` |
| 请求体超过限制 | 413 | `false` | `request body is too large` |
| 未预期异常 | 500 | `false` | `internal server error` |

每个 HTTP 请求由服务端在入口生成唯一 `request_id`，并在所有响应的 `X-Request-ID`
header 返回；客户端提交的同名 header 会被忽略。错误响应同时在 JSON body 写入同一个
`request_id`，成功响应体仍保持 `MemoryAPI` 原返回值，不插入额外字段。该 ID 只用于响应、
日志和审计关联，不参与 actor、target 或权限判定。429 响应额外返回 `Retry-After: 1`，表示
客户端可按整数秒退避；其他状态不返回该 header。CLI 本地调用与 HTTP 共用
`core/error_response.py` 的领域错误状态及脱敏规则，本地错误也带独立 request ID；
命令行参数解析错误仍使用 CLI 退出码。MCP 与旧进程内 legacy dispatch 不受影响。

HTTP 与本地 CLI 保留 OpenAI SDK `RateLimitError` 类型，错误体的 `error` 为
`RateLimitError`，不转换为 `InternalError` 或领域 `RateLimitedError`。消息使用上表固定
文案，不回传上游错误详情；HTTP 沿用 `Retry-After: 1`，不透传供应商的重试头。
其他未映射 SDK 异常仍按未预期异常处理。本契约不增加自动重试或修改现有重试配置。
查询改写后端已包装为 `LLMServiceError` 且 `upstream_status == 429` 的限流，由解析器转换为
领域 `RateLimitedError`，沿用其 429 错误体和退避头；单空间与跨空间搜索遵循相同规则。
SDK/shared Portal 的搜索限流同样保留错误类别，返回固定 `message` 和 `retryable=true`，
携带 `Retry-After: 1`；共享传输只转交脱敏错误体，不暴露供应商响应详情。

## 范围 / 边界

**管什么**：
- 统一对外 Core API（形态无关）：所有接入形态（SDK/CLI/Skill/MCP/HTTP·gRPC）最终映射到 `MemoryAPI`
- 鉴权执行点（PEP）：从请求安全上下文取 actor，调用 `Authorizer.authorize` 做入口鉴权
- 入口审计：写审计事件到 `AuditLogger`
- 参数装配：将调用侧参数装配为控制层可消费的内部结构
- 鉴权驱动的编排：按 `security.auth.actor` 决定资源可见范围、生成并回注系统谓词、按判权结果决定取数范围。不变量 9（授权路由值回注查询）与 12（分页命中后逐条 READ 鉴权）是这一职责的两处既有形态；跨空间检索的候选空间枚举、逐空间判权与逐空间系统谓词的生成同属此列。**范围以「判权本身及其直接输入输出」为限**，其余属机械计算或 I/O 编排，落控制层 `control/collective/`，本层只提供回调：

  | 机械部分 | 落点 | 本层提供 |
  |---|---|---|
  | 写入候选空间的渲染、排序与上限截断 | `collective/write_targets.py` | `can_write` 判权回调 |
  | 跨空间的取数上界摊配、召回扇出与结果合并 | `collective/cross_space_recall.py` | `recall` 回调、已判权的空间目标与逐空间谓词 |
- 同步/异步桥接：为同步形态桥接引擎异步协程；统一经 `common/loop_runner.run_coro_sync`，无活动事件循环时等价 `asyncio.run`，活动循环内改在独立守护线程执行并阻塞调用线程；`LoopRunner` 自有 loop 线程内直接抛 `RuntimeError`——阻塞该 loop 会与桥接协程提交回它的任务互相等待（行为与限制见 [`F01`](../features/api/F01-memory-api-impl-design.md) §4）

**不管什么**：
- 不做业务编排逻辑（全部委托 `jiuwen_memory/control`）——指内容如何抽取、演进、索引这类加工编排；上条所述的鉴权驱动编排不在此列，它是 PEP 职责的延伸。判据是「移出本层是否还能按 `security.auth.actor` 裁决」：逐空间判权循环移出即 PEP 分裂为两处，故留本层；候选集合的计算与跨空间的召回扇出都不读 `security`——前者在判权之前、后者在候选集与谓词都已定妥之后，故不留。逐空间构造 `RetrievalQuery` 的循环本身就是取数编排，随扇出一并移出
- 不直接操作存储
- 不调用 LLM / 构建 / 检索。此处「调用」指调用该层的**算子**——有 Producer 注册、实现可替换、访问模型或存储的组件（`Router` / `Evolver` / `Classifier` / `IndexBuilder` 等）。引用该层导出的类型与无状态纯函数不在此列（见 `construction/router.py` 模块文档：「API 层引用构建层类型是既有形态，依赖方向为 API → 构建，无环」）。归属判定算子的调用落在控制层的 `control/collective/routing.py`，本层调控制层
- 不做 admin 策略存储（直达 PolicyManager）

## 不变量

1. **本层是薄封装 + PEP**：数据面委托 `MemoryEngine`，治理面委托 `Governor`，授权判定委托 `Authorizer`，授权状态管理使用其具名 `GrantStore`，调度面委托 `Scheduler`，策略面直达 `PolicyManager`。API 不实现跨层业务编排，真实处理逻辑由 control 层算子及其下游 construction/retrieval/storage 完成。
2. **调用方身份不下沉**：鉴权通过后只透传已鉴权的 target `scope`，`security` 及其中的 actor 不传入控制层。
3. **`security` 为必填安全输入**：类型为 `common.security.types.RequestSecurityContext`，由接入层的 `authenticated()` 产出，调用方不得自行拼装；actor 从 `security.auth.actor` 取。除 `check_write` 为兼容原第二位置参数而保留 `(scope, security, *, ...)` 外，其余方法均为 keyword-only。
4. **search 参数拆分**：`context: Context` 在本层边界拆开——`context.scope` 作独立轴穿透，`context.extensions` 写入调用级 options；约定 key `context.extensions["max_tokens"]` 由 API 边界解析为 int 后写入 `RetrievalQuery.max_tokens`，并从透传 extensions 中移除；约定 key `context.extensions["query_context"]` 校验为字符串序列、转为 tuple 后写入 `RetrievalQuery.query_context`，同样从透传 extensions 中移除，只作为 parser 输入，不参与鉴权或硬过滤；`Context` 对象本身不进控制层。
5. **admin 不经 Engine**：admin_get/set/all 直达 PolicyManager。
6. **管理面闸门 = 根 scope**：无具体 target scope 的方法（admin_*、全局 audit）以根 scope `Scope()` 为鉴权目标——「能对根 scope 行权」即管理员闸门；租户数据/治理方法仍按各自 target scope 鉴权。
7. **`as_of` = valid-time 回溯点**：`search`/`get` 的 `as_of` 沿系统相信时间轴回溯，返回「那时被认为有效」的版本（`get` 沿 `supersedes` 版本链定位）；`None` 表示当前态。
8. **target scope 兜底**：`delete` 等以 `selector.scope or 根 scope` 为鉴权目标——未限定 scope 的跨范围操作退到根闸门，要求更高权限。
9. **路由鉴权绑定数据范围**：路由型 Authorizer 依据请求中的字段选择策略时，
   API 必须把同一个授权路由值作为系统过滤谓词回注查询，避免「按 A 类型授权、读取
   B 类型数据」。系统谓词与用户 `filters` 以外层 `AND` 合并。
10. **space 是租户隔离单元**：`Scope.space` 参与鉴权、存储命名空间、索引过滤和审计 actor/target 过滤；`scope.require_space=true` 时，具体 target scope 缺少 `space` 的数据/治理操作在 API 层拒绝。org 级 `create_space/list_spaces` 使用 `Scope(org=...)` 做管理面鉴权，不受该策略拦截。
11. **space policy 在 API 边界生效**：已创建 space 的 `principal_path` 由 `SpaceManager.get_policy` 提供，API 在授权判定前写入 `PermissionContext.metadata["principal_path"]`；调用级 metadata 不能覆盖 space policy。
12. **list 按实际资源二次鉴权**：请求显式给出的 `memory_types` 先做类型级鉴权；Engine 再以当前分页实际命中的 MemoryUnit 真源元数据返回权限上下文，API 逐条 READ 鉴权，全部通过后才返回内容。extensions 中仅 `routing_fields()` 声明的路由键参与权限路由，且对应路由值必须作为系统过滤条件回注。
13. **list 过滤和计数在 KV 内完成**：API 复制 `extensions`、规范化 `filters` 后完整下推；返回 `MemoryListResult.items` 当前页和分页前精确 `count`，不以 `len(items)` 代替总数。
14. **六类动态配置不走业务入参**：能力开关、prompt 全文、LLM/Embedder/Reranker 的 model/api_key/url、Store 连接或 `*.active` 等由 `ConfigSource.fetch` 提供（见 S08）；`add`/`search`/`evolve`/`list` 不得把上述值解释为配置写入。调用侧可传 prompt **key**、`memory_type`/pipeline 等业务选择子。
15. **安全输入唯一且不可自造**：`security` 只能来自受控构造入口——接入形态经 `jiuwen_memory_entry.core.auth_middleware.authenticated()`，进程内直连经 `common.security.request_context.internal_context(authenticator)`。请求 payload 不得声明 actor / request_id / surface。（曾存在的 `legacy_request_context` 过渡桥已随 PR2 删除。）
16. **授权面使用安全域授权类型**：`grant`/`revoke` 的公共类型是 `common.security.types.Grant` / `Action`；`grant_id` 由服务端生成、`revoke` 按 `grant_id` 精确定位——缺失 ID 拒绝，未知 ID 幂等无副作用，授权状态真源是 Authorizer 的具名 `GrantStore`（见 S10 的公开授权管理能力）。
17. **层级能力默认关闭**：普通 `add` 默认不建父树；只由显式 `evolve(..., mode=EvolveMode.HIERARCHY, hierarchy_options=...)` 或启用的后台策略触发。显式建树在 `hierarchy.enabled=false` 时生成成功跳过任务；层级查询由 search 的新增可选参数提供，展开与上卷契约见 S04。
18. **三类遍历严格分离（目标）**：`trace` 只沿 `provenance`；树下钻由 search 的 expand_depth 参数沿 `HierarchyRef` 完成；`get(as_of)` 只沿 `supersedes`/valid-time；L0/L1/L2 仅表示同一 unit 的披露层。
19. **API 与 Control 的职责边界**：API 只负责协议边界工作——输入形状和兼容参数校验、请求对象装配、`security.auth.actor`/target `scope` 的 PEP 鉴权、权限路由过滤回注、入口审计以及同步/异步桥接。API 不得调用 LLM、Extractor、Classifier、IndexBuilder、Retriever 或 Store，也不得实现写入、去重、版本、生命周期、检索排序和后台任务编排。
20. **委托对象按职责分流**：数据面 add/search/list/get/update/delete/evolve 经 `MemoryCommandService` / `MemoryQueryService` 委托 `MemoryEngine`；治理操作经 `GovernanceService` 委托 `Governor`；`delete_space` 的 purge+delete 事务经 `SpaceLifecycleService`；任务状态和取消委托 `Scheduler`/`IngestJobController`；跨 scope 授权委托 `Authorizer` / `GrantStore`；策略读写委托 `PolicyManager`；space 普通 CRUD 委托 `SpaceManager`。这些是控制层 typed 端口或算子的直接委托，不属于 API 自行实现业务逻辑。
21. **Space 删除事务在 Control**：`delete_space` 鉴权后调用 `SpaceLifecycleService`（先 `MemoryEngine.purge_space`，再 `SpaceManager.delete`，并把 purge 条数累加进 `deleted_counts` 的 `memory` / `index` / `kv`）。purge 失败则不删 space；purge 成功而 metadata delete 失败时抛 `PartialFailureError`（`retry_action=delete_space`），不得报告完整成功。重试同一入口：purge 对空空间幂等，第二步再删元数据。API 只授权、调用该端口、使 membership 缓存失效并记录入口审计；不得在 API 内联 purge+delete 或实现索引删除/存储遍历。
22. **业务逻辑下沉可验证**：新增数据面语义时，API 侧只增加契约校验/参数装配/授权映射，具体行为必须在 `MemoryEngine` 或对应 Control/Construction/Retrieval 算子中实现。API 单测应使用 spy/mock 验证委托，Control 单测应覆盖真实行为，禁止只在 API 单测中覆盖业务分支。
23. **Access 只依赖本包**：`jiuwen_memory_entry/` 与 `jiuwen_memory_adapter/` 只 `import jiuwen_memory.api`，不得 import `jiuwen_memory.api.memory_api_impl` 或其他内核包。协议转换所需的 DTO、枚举、异常、`internal_context` / `new_request_context` / `build_dev_authenticator` / `Surface` / `Credentials`，以及日志脱敏辅助函数 `install_privacy_filter` / `metadata_for_log` / `redact_for_log` / `scope_for_log` 由本包重导出。这四个辅助函数只处理 Python logging 参数，不增加 HTTP DTO 字段，也不改变 `MemoryAPI` 方法签名或响应。公开装配是 `assemble` / `assemble_runtime` / `assemble_server_runtime`（`config=dict | Config | None`），Access composition root（`jiuwen_memory_entry/core/server.py`）不 import `jiuwen_memory.config`，不访问内核实现私有成员。`Kernel` / `build_kernel` / `LocalMemoryAPI` 不是公开导出；公开运行时与 `Server` 不暴露 `kv` / `storage` / `space`。
24. **经验写入的缺省落点鉴权（mem2.0）**：经验类别的写入（`memory_type` 落在无回退类别集合）且不带 `coords` 时，缺省落点由部署配置 `globals.experience` 的 `default_space` 给出（v3 §2）——为 `own` 时落点即写入落点（现有逻辑已校验，此处空过）；为空间名时 `add` / `add_async` 须对该经验空间（主体同组织 + 该空间名）单独按 WRITE 鉴权，无权返回权限错误。带 `coords` 的写入由落点判定计算候选空间时校验（现有逻辑）。未配置经验的部署不在此报错——引擎的 profile 准入（不回落默认 profile）兜底拒绝。关联决策见 [经验记忆与技能沉淀](../features/construction/F14-experience-memory-and-skill.md)。
25. **经验检索范围**：经验检索只支持单空间；显式具名流程在鉴权前合入配置的固定类型范围。详见 [经验记忆检索](../features/retrieval/F14-experience-retrieval.md)。
    个人空间的成员表为空且只登记一个用户归属主体时，该用户本人可 `get` 本空间中作者为
    `system:experience` 的经验条目。该例外按请求条目及实际返回快照的真源信息判定。
26. **经验写入的生产者标记注入（mem2.0 §2.1）**：`memory_type` 落在无回退类别集合的写入，接口层把认证结果的生产者主体（从 `security.auth.actor` 推导）与凭据指纹（`AuthContext.credential_id`）写进 `system_metadata` 的内核保留键 `_producer_principal` / `_producer_credential`，覆盖请求中的同名键——调用方自报的接入方标识不可信，补报核对与外部结果阈值都按生产者取值。两个键属 `KERNEL_SYSTEM_METADATA_KEYS`，调用方经入参写入在边界先被拒（先拒后写）。凭据指纹为空串时恒写键不省略。主体维全空的调用方（运维通道）跳过注入——经验写入在评价算子按「缺少生产者标记」拒绝。其余写入不带这两个键。

## 接口契约

`MemoryAPI` 定义在 `jiuwen_memory/api/memory_api.py`。下列各节按委托面划分；方法总览标明状态与详细介绍所在小节。文档明确**不对外暴露**的能力（`link`、独立 `MemoryAPI.expand`）不列入本契约。

### MemoryAPI 方法总览

下表「特性文档」列的裸编号均指 `docs/features/api/`；跨目录文档以目录名标注。

| 分面 | 方法 | 状态 | 详细介绍 | 特性文档 |
|---|---|---|---|---|
| 数据面（委托 MemoryEngine） | `add` | 已实现 | [add / add_async](#add--add_async) | F01、F02、F04 |
| 数据面 | `add_async` | 已实现 | [add / add_async](#add--add_async) | F01、F02、F04 |
| 数据面 | `batch_add` | 已实现 | [batch_add / batch_add_async](#batch_add--batch_add_async) | F03、F04 |
| 数据面 | `batch_add_async` | 已实现 | [batch_add / batch_add_async](#batch_add--batch_add_async) | F03、F04 |
| 数据面 | `check_write` | 已实现 | [check_write](#check_write) | 无独立 F；实现见 F01 PEP |
| SDK 数据面 | `supports_video_ingest` / `prepare_video_ingest` | 已实现 | [本地视频准入](#本地视频准入) | F09 文档模式 |
| 数据面 | `submit_ingest` | 已实现 | [submit_ingest](#submit_ingest) | 无独立 F；实现见 F01 PEP / F05；`occurred_at` 见 F06 |
| 数据面 | `search` | 已实现；平铺参数包含可选层级查询与 query rewrite | [search](#search) | F01、F04、retrieval/F09；层级见 common/F08 |
| 数据面 | `list` | 已实现 | [list](#list) | F01、F04 |
| 数据面 | `get` | 已实现 | [get](#get) | 无独立 F；实现见 F01 |
| 数据面 | `update` | 已实现；`MemoryPatch.hierarchy` 尚未实现 | [update](#update) | F01、F04；层级见 F08 |
| 数据面 | `batch_update` | 已实现 | [batch_update](#batch_update) | F10 |
| 数据面 | `delete` | 已实现 | [delete](#delete) | 无独立 F；实现见 F01 |
| 数据面 | `evolve` | 原有四种演进与 dreaming | [evolve](#evolve) | F01、F02 |
| 数据面（文档模式，经 Engine 窄端口） | `read_md_file` | 已实现；仅文档模式可用 | [read_md_file](#read_md_file) | F08 |
| 数据面（文档模式） | `edit_md_file` | 已实现；仅文档模式可用 | [edit_md_file](#edit_md_file) | F08 |
| 数据面（文档模式） | `delete_md_file` | 已实现；仅文档模式可用 | [delete_md_file](#delete_md_file) | F08 |
| 任务面（委托 Scheduler / IngestJobController） | `job_status` | 已实现 | [job_status](#job_status) | F01 |
| 任务面 | `job_cancel` | 已实现 | [job_cancel](#job_cancel) | F01 |
| 治理面（委托 Governor） | `inspect` | 已实现 | [inspect](#inspect) | F01 |
| 治理面 | `trace` | 已实现 | [trace](#trace) | F01 |
| 治理面 | `audit` | 已实现 | [audit](#audit) | F01 |
| 授权面（委托 Authorizer / GrantStore） | `grant` | 已实现 | [grant](#grant) | F01 |
| 授权面 | `revoke` | 已实现 | [revoke](#revoke) | F01 |
| Space 管理面（委托 SpaceManager） | `create_space` | 已实现 | [create_space](#create_space) | F01 |
| Space 管理面 | `get_space` | 已实现 | [get_space](#get_space) | F01 |
| Space 管理面 | `list_spaces` | 已实现 | [list_spaces](#list_spaces) | F01 |
| Space 管理面 | `update_space` | 已实现 | [update_space](#update_space) | F01 |
| Space 管理面 | `archive_space` | 已实现 | [archive_space](#archive_space) | F01 |
| Space 管理面 | `delete_space` | 已实现；仅 `PURGE`。`FORGET`/`ARCHIVE`/`DOWNWEIGHT` 尚未实现 | [delete_space](#delete_space) | F01 |
| Space 管理面 | `export_space` | 已实现 | [export_space](#export_space) | F01 |
| Space 管理面 | `space_usage` | 已实现；`index_count` / `audit_count` 尚未实现 | [space_usage](#space_usage) | F01；缺口见 S03 |
| Space 管理面 | `get_space_policy` | 已实现 | [get_space_policy](#get_space_policy) | F01 |
| Space 管理面 | `set_space_policy` | 已实现 | [set_space_policy](#set_space_policy) | F01 |
| Space 管理面 | `list_space_members` | 已实现 | [list_space_members](#list_space_members) | F01 |
| Space 管理面 | `add_space_member` | 已实现 | [add_space_member](#add_space_member) | F01 |
| Space 管理面 | `remove_space_member` | 已实现 | [remove_space_member](#remove_space_member) | F01 |
| 运行时策略面（直达 PolicyManager） | `admin_get` | 已实现 | [admin_get](#admin_get) | F01 |
| 运行时策略面 | `admin_set` | 已实现 | [admin_set](#admin_set) | F01 |
| 运行时策略面 | `admin_all` | 已实现 | [admin_all](#admin_all) | F01 |
| 接续面（委托 ContinuityService） | `continuity_task` | 已实现 | [continuity_task](#continuity_task登记查询和关联任务) | construction/F11 |
| 接续面 | `continuity_relation` | 已实现；角色模式 | [continuity_relation](#continuity_relation登记复核或撤回关系) | construction/F11 |
| 接续面 | `continuity_recover` | 已实现 | [continuity_recover](#continuity_recover核对未知写入与修复投影) | construction/F11 |
| 治理面（接续来源） | `quarantine_source` | 已实现 | [quarantine_source / release_source](#quarantine_source--release_source来源隔离与解除) | construction/F11 |
| 治理面（接续来源） | `release_source` | 已实现 | [quarantine_source / release_source](#quarantine_source--release_source来源隔离与解除) | construction/F11 |

---

### 群体记忆带来的契约变更（F07）

契约细节、判定规则与决策取舍见 [F07-collective-memory-design.md](../features/control/F07-collective-memory-design.md)。「已落地」指内核已实现；接入层改造另计。

群体项目日记从可信绑定继承来源坐标。检索和日期文档读取只允许当前有效成员访问 project、team、group 完全匹配的日记。物理行切片在坐标过滤前应用。缺少 team 的日记由同一用户通过 Portal 管理，长期记忆仍按落点共享。

| 入口 | 变更 | 兼容性 | 状态 |
|---|---|---|---|
| `add` / `add_async` | 签名不变。`scope` 仍必填、语义不变；`system_metadata["coords"]` 在参数袋里即表示落点交由判定 | 向后兼容，不带该键的调用方行为不变 | 已落地 |
| `batch_add` / `batch_add_async` | 签名不变，批级 `scope` 仍为缺省值（逐项自带即可整批省略）。批级参数袋带 `coords` 键即转入归属判定；坐标取自批级 `system_metadata["coords"]`，逐项携带即拒绝 | 向后兼容 | 已落地 |
| `search` | 签名不变。归属坐标经 `Context.extensions["coords"]` 传入，供收窄维谓词取值；`Context.extensions["spaces"]` 在参数袋里即转为跨空间检索 | 向后兼容，不带这两个键的调用方行为不变 | 已落地 |
| `RecallChannel` | 新增取值 `space`，标记跨空间检索里某个空间整体召回失败 | 向后兼容；穷举该枚举的调用方须容纳新取值 | 已落地 |
| `delete` | 入参 `DeleteSelector` 新增 `filters`，空选择器判据随之纳入该字段；实体删除后的跨空间清理由接入方经本入口逐个执行 | 向后兼容 | 已落地 |
| `add` | 新增可选 `operation_id`；给出时同一次调用的输出（含去重复用）以 `AddReceipt` 保存，可由进程内 `operation_receipt` 查询，重放同一 ID 不重复写入；回执按认证主体与 operation_id 隔离，只对同一主体、同一 scope 可见，返回前必须重新做可信上下文与写权限校验；同一 ID 带不同内容重放返回 `ConflictError`；重放输出重新剥离瞬态元数据；`outputs[].created` 区分本次新建与去重复用；`operation_id` 进 Agent 工具（MCP `memory_add` / `memory_add_async`），不进 HTTP/CLI 契约。创建期 `system_metadata` 可带归属键 `sync_created_by` / `sync_initial_digest`：只在创建时可写，内核不据其判定、只在去重合并与更新时保留；`update` / `batch_update` 改写它们返回 `ValidationError`。本机同步引擎经此写入，不另设端口 | 向后兼容（默认 None / 无该键） | 已落地（当前为进程内回执，持久化待补） |
| `batch_add` / `batch_add_async` | 新增可选批级 `operation_id`，与 `add` 同义：整批是**一次**逻辑写入、对应一张回执，与单条回执同表、同键空间、同上限，`operation_receipt` 可查（回执 `scope` 为批级 `scope`（org 为空时补为调用方 org），未给则为 `Scope(org=调用方 org)`；探测须传与回执 `scope` 精确相等的值）。重放判据为同 ID 且各项正文按序一致，一致则返回首次的实际结果（含被拒项）不重写，不一致或同 ID 并发返回 `ConflictError`；重放前对已提交项的 scope 逐项复核写权限。判据**只比较各项正文**：同一 ID、同样正文但换了逐项 scope / metadata 时照样重放首次结果、不报冲突。批内含接续项（`BatchWriteItem.continuity`）时拒绝批级 `operation_id`。它与逐项结果 `BatchWriteOutcome.operation_id`（接续事件幂等键）不是一回事。批级与逐项 `system_metadata` 同样接受创建期归属键（逐项覆盖批级）。`operation_id` 进 Agent 工具（MCP `memory_batch_add` / `memory_batch_add_async`），不进 HTTP/CLI 契约 | 向后兼容（默认 None） | 已落地（当前为进程内回执，持久化待补） |
| `supports_operation_receipt` / `operation_receipt` / `receipt_evicted` / `receipt_epoch` | 写入回执的进程内可信探测，声明为 `MemoryAPI` 的非抽象默认能力：`supports_operation_receipt()` 默认 `False`，其余默认抛 `UnsupportedCapabilityError`（`receipt_epoch` 默认空串）。调用方先查能力再探测，不得按 `hasattr` 猜；非抽象故不进 HTTP/CLI/MCP 传输契约。`operation_receipt` 的查找本身不鉴权（未命中不泄露任何信息），命中后在返回前复核可信上下文与回执 scope（批量按已提交项 scope）的 WRITE；`receipt_evicted` 区分回执被容量淘汰与从未写入 | 向后兼容（新增非抽象默认成员） | 已落地 |
| `delete` | `DeleteSelector.expected_digests` 按单元 ID 携带预期内容摘要；非空时只有摘要仍一致的候选被删除，返回值只含实际删除的 ID。能力查询 `supports_conditional_delete()`，后端不支持时必须拒绝并返回 `UnsupportedCapabilityError`，不得降级为普通删除 | 向后兼容（默认空字典） | 已落地（当前后端无原子比较删除，统一拒绝） |
| `list` | 不读归属坐标，但注入第一族系统谓词 | 行为变更：个体空间内不再返回不可见条目 | 已落地 |
| `list_spaces` | `cursor` 标记废弃；`limit` 由每页条数改为返回条数上限 | 签名不变，翻页语义变更 | 已落地 |
| `create_space` | 签名不变；入参 `SpaceSpec` 新增 `owner` 字段，供开通服务声明归属主体或显式不登记 | 向后兼容 | 已落地 |
| `job_status` / `job_cancel` | 本表归属判定改造未改签名；返回值 `JobInfo.mode` 的取值域由任务类名改为演进模式（`EvolveMode` 的值），无演进模式的任务仍回落类名。后续 #285 为 job_cancel 增加可选 scope，见任务面契约 | 行为变更，不受两个开关约束：鉴权点按该取值决定任务入口取哪个动作，类名区分不了遗忘与抽取 | 已落地 |

`scope` 语义不变：它就是落点，且保持必填。落点也可以不由调用方指定、改由归属判定选择，这时在写入侧参数袋里放 `system_metadata["coords"]` 请求判定，候选空间集合由归属坐标推出、落点由判定算子在集内选择。分流判据是该键在不在，与 `scope` 的取值形态无关——键由调用方主动放入，而 `space` 为空是调用方什么都没表达时的取值，拿它触发另一条路径等于由内核解读缺省状态。`space` 非空也不否决判定请求：上游网关按自己的租户或应用标识填 `space` 是常见形态，那个取值不是本系统的空间标识，以它否决则这类接入方无路可走（直写要求空间已登记，未登记即判权拒绝）。给了 `coords` 即交出落点决定权，`scope.space` 在这条路径上不参与落点计算，真实落点由返回的记忆单元携带。两处都没有声明时拒绝，替换的是同一形态下原本含义模糊的判权拒绝。走判定路径时入参 `scope` 的主体维与 `org` 仍须与身份一致，不静默丢弃。条目的可读范围由所在空间的权限决定，写入侧不设条目级的可见性声明入参（F07）。

**归属坐标经参数袋传入**。写入侧使用 `system_metadata["coords"]`，检索侧使用 `Context.extensions["coords"]`，取值为 `dict[str, str]`，由 API 在运行期解析，免于扩展接口形参或 `MetadataValueType`。启用路由时，API 在入口取出坐标，用于归属判定或生成判定表声明的收窄谓词。该参数是瞬态字段，检索侧取出后不随 options 透传给自定义检索模块。检索坐标不进入鉴权入参，可信身份仍来自 `security`。

无路由时，检索保留 `coords` 扩展字段供自定义检索模块使用。文档模式下，`search` 同时读取非空字符串 `coords.project`，生成 `system_metadata.project IN ["", project]`，与调用方的 `filters` 取交集。项目坐标缺失或为空时，仍可用显式 `filters` 选择项目。索引在没有项目谓词时只召回未指定项目的文档。

**跨空间检索不另设入口，同样经参数袋分流**：`Context.extensions["spaces"]` 键在即跨空间，取值 `list[str]`，空列表表示「调用方可读的全部空间」。跨空间不是新的检索算法，是在单空间召回之上套的一层编排（候选空间 → 逐空间判权 → 按上界分配取数 → 逐空间召回 → 轮转合并），两族谓词与召回复用同一份实现；拆成两个入口即同一件事有两处契约，接入方须先判断部署形态才知道该调哪个，且两处一旦分叉就出现「一个入口挂了谓词、另一个没挂」的绕过通道。判据同样取键的有无：取值判空则「查我能读的全部空间」这层意图只能靠缺省状态表达，与「没打算跨空间」不可区分。取值为 `None` 按非法拒绝，不当作空列表——网关把未填字段序列化成 `null` 时若按空列表处置，一次本意为单空间的检索会静默扩到全部可读空间。

跨空间形态下 `search` 有三处差异，其余与单空间路径一致：

| 项 | 差异 |
|---|---|
| `context.scope` | 只取 `org` 维定组织边界，空间维由候选集给出、传了不生效 |
| 无权的候选空间 | 逐个剔除并记入 `RetrievalResult.errors`（`ChannelError`，`channel=space`、`error_type=PermissionDeniedError`）；候选集非空而一个都读不到时抛 `PermissionDeniedError`，与单空间路径同一处置。候选集为空是合法空结果，不抛 |
| 时延 | 随候选空间数线性增长，上界由 `space.fanout_limit` 约束 |

未装配判定算子（未声明 `router` 配置命名空间）时，上述写入侧变更全部不可达：判定表为空、`coords` 键不产生落点、`space` 为空照旧直写，全链路行为与改造前一致。装配条件是分流判据的一半，缺它则未装配部署里以空 `space` 为落点的既有调用会撞上「写入落点未声明」。这是可灰度上线的前提。

---

### 数据面（委托 MemoryEngine）

#### add / add_async

**状态：已实现**

```python
def add(
    content: str,
    scope: Scope,
    source: Modality = Modality.TEXT,
    *,
    security: RequestSecurityContext,
    assets: list[str] | None = None,
    tags: list[str] | None = None,
    system_metadata: dict[str, MetadataValueType] | None = None,
    user_metadata: dict[str, MetadataValueType] | None = None,
    occurred_at: datetime | None = None,
    event_time: datetime | None = None,
) -> list[MemoryUnit]: ...

async def add_async(...) -> list[MemoryUnit]: ...  # 签名同 add
```

同步写入：鉴权 WRITE→委托 Engine→阻塞至 hot path 完成。infer/procedural 触发时返回 `created_ids` 对应的派生单元（可空），否则返回原始单元。`add_async` 为异步写入：直通 Engine 协程，供事件循环形态使用。

`source` 必须位于当前装配 Normalizer 的 `modalities()` 能力集合内。动态请求不受支持时在规约和落盘前抛 `UnsupportedCapabilityError`；各接入形态在协议边界稳定映射该领域错误，HTTP 映射为 400。媒体 URI 只有在对应模态被 Normalizer 声明支持后才能进入规约逻辑，不支持的媒体不得将 URI 字符串作为 content 写入。

##### 可选 Entity Schema 装配

Entity Schema 抽取复用统一的 `assemble(config)` 装配入口。
`globals.schema_enabled` 默认 `false`；只有装配时显式设为 `true` 才注册 Schema
target。调用方还必须在配置中显式选择 Schema Extractor 和 Schema Evolver；
仅打开注册开关不改变默认 target 及写入语义。Schema 写入仍使用
`add(..., system_metadata={"infer": True})`。开关关闭但显式配置 Schema target 时装配失败。

##### infer 开关（add 的同步抽取语义）

`add` 的 `system_metadata["infer"]` 是调用级开关，控制写入时是否同步抽取派生记忆（对齐 mem0 `add(infer=True)`）：

- **真值判定**：`str(system_metadata.get("infer", "")).strip().lower() == "true"`——大小写/
  空白不敏感，字符串 `"true"` 和布尔值 `True` 均会触发；`"false"`/`False`/缺省/
  空值走默认路径。
- **`infer="true"`**：原始记忆落 `/messages/{id}` 真源但**不建索引**；hot path
  同步走 `Engine → Evolver.evolve(units, EXTRACT)`。`OrchestratingEvolver`
  以 `_dedup_batch` 完成判定与落盘，`DynamicEvolver` 走
  extract → consolidate（只判定）→ reflect → 落盘；**不提交** background EXTRACT。
  Engine 从 `EvolveResult.created_ids` 反查并返回派生单元，因此 ADD/SUPERSEDE
  返回新派生单元，只有 UPDATE/NOOP 时合法返回空列表。
- **缺省 / 非 `"true"`（infer=false）**：原文经 `classifier.classify` 打 tier+tags（纯 LLM 抽取 episodic/semantic/procedural + 1-3 个 tags）→ 落盘 `/memory/{id}` + 建索引。classifier 未注入时跳过（tier 保持 EPISODIC 默认，向后兼容）。返回原始单元列表。
- **evolver 缺失**：`infer="true"` 但装配未注入 `Evolver` 时 Engine 抛 `RuntimeError`——装配问题暴露而非静默降级。默认装配 `evolver: orchestrating` 总是注入。
- **候选生成失败**：普通和动态写入在生成候选时遇到模型超时或服务错误时，`LLMTimeoutError` 和 `LLMServiceError` 的 `during_extraction=True` 表示本次抽取尚未提交派生记忆。此时原始上下文可能已保留。HTTP 状态码与错误名称沿用对应模型错误契约。

##### procedural 开关（add 的过程记忆抽取）

`add` 的 `system_metadata["procedural"]` 是独立于 infer 的调用级开关（详见 F02 决策8）：

- **`procedural="true"`**：原文**不落 KV**；喂 `Evolver.evolve(units, EXTRACT)`。extractor 把本轮汇总成一条 PROCEDURAL 执行历史，再由 Evolver 落盘（`DynamicEvolver` 也走父类 procedural 路径，不判定）。
- procedural 与 infer 同传时按 procedural 语义：原文不落 `/messages/`、不收集
  context、不去重。语义是"把这轮做了什么记成一条可检索 how-to"。

##### 经验轨迹写入（mem2.0）

AutoSwarm HTTP 适配的经验轨迹请求包含 `installation_binding`、`trajectory_id`、`session_id`、`trajectory` 和可选 `previous_trajectory_id`；`trajectory` 包含 `messages` 及可选 `context`、`retrieved`。HTTP 宿主绑定安装、固定项目、认证主体及会话标识，不接受调用方的 Scope、模型配置或外部评分。适配器从轨迹计算工具次数并直接调用现有 `add`。返回 `status=processed`、`created`、`unit_ids`；重复轨迹沿用内核幂等规则，`created=0` 也是正常结果。仅包含 `query` 的请求在部署经验落点内按类型检索至多三条经验并返回使用引用。HTTP 装配和安装空间授权只对 AutoSwarm 生效。设计见 [AutoSwarm 经验记忆接入](../features/entry/F15-autoswarm-experience.md)。

AutoSwarm HTTP 的 `ensure`、`portal`、`recall` 和 `capture` 响应携带 `installation_binding`。Desk 将该标识保存在轨迹请求的 payload 顶层，随安装 ID 在重试和重启恢复时原样提交。标识仅用于比对原始绑定，不能替代安装凭据或指定项目。服务端按当前安装记录复核，标识缺失或失配的有效轨迹返回 `status=processed`、`created=0`、`unit_ids=[]`、`reason=installation_unavailable`。捕获模式独立按提交时的策略判断，仅 `all` 可写入。只含 `query` 的经验查询无需携带标识。

AutoSwarm Agent 画像复用受信 `agent_capability` 写入分支。每条已复核样本带一个能力维度（`development`、`testing`、`data`、`research`、`office`、`multimodal`）、整数分数 1–5、验收结论、任务 ID 和复核版本；验收为真时分数为 3–5，拒收或失败时分数为 1–2。Portal 以每个任务最高复核版本作为一个样本，对有分数样本取算术平均并四舍五入到一位小数；无样本显示 3.0 并标记暂无样本。无评分的旧样本仍可查看详情，不计入平均值。用户评分覆盖按项目空间、Agent 和维度保存在记忆 home 的 `data/autoswarm-agent-profile-scores.json`，范围 1.0–5.0、精度一位小数；清除覆盖后显示自动平均值。完整分类、评分定义及 UI 行为见 [AutoSwarm HTTP 与经验记忆接入](../features/entry/F15-autoswarm-experience.md)。

`add`（及 `add_async`/`batch_add*`）不新增方法承载经验轨迹——`system_metadata["memory_type"]="experience"` 即转入经验管线（落点鉴权见条目 24、生产者标记注入见条目 26；设计见 [经验记忆与技能沉淀](../features/construction/F14-experience-memory-and-skill.md)，判定更新链见 [经验记忆与技能沉淀](../features/construction/F14-experience-memory-and-skill.md)）：

- **`content` 为轨迹 JSON 对象**：`messages` 必填（元素带 `role`）；`retrieved` 可选（`[{id, ref}]` 使用记录，与 `retrieved_count` 核对）；`context` 可选背景块（预定义字段 `turn` / `started_at` / `ended_at` / `end_state` / `project` / `model` / `framework` / `extra`，v3 §2.1）。
- 工具调用以 `tool_calls[].id` 关联工具结果的 `tool_call_id`，名称和参数写入 `function.name` 与 `function.arguments`，参数采用 JSON 字符串。评价侧兼容已存轨迹把名称和参数直接放在调用对象上的格式。
- 第三方轨迹的工具结果用布尔字段 `is_error` 表示是否有明确的工具错误。历史读取、Hook 和 MCP 将宿主失败标记、已识别的非零命令退出码或步骤 `error=true` 映射为 `true`。没有错误证据时为 `false`，不据此认定任务成功。工具失败和任务最终成败分别判定。
- 已配对的第三方前台验证命令可在工具消息上携带 `command_result`，仅含 `command` 字符串与整数 `exit_code`。接入层保留工具原名，将命令参数统一到 `function.arguments` 的 `command` 字段。评价时按 `context.framework` 与工具名复核，命令必须一致且属于允许的单条检查，退出码须为整数 0。只有模型明确引用候选消息并确认任务成功时才采用 `tool_verified`。原生 Swarm 仍从工具消息正文读取命令和退出码。
- **概要字段走 `system_metadata`**：`trajectory_id` 必填；`previous_trajectory_id`（反馈回填关联）、`tool_call_count`、`retrieved_count`、`external_score`（0-1，外部结果补报——轨迹已处理完时只按补报更新判定，不作为新轨迹）可选。
- 原文与轨迹记录同级别加密（`/trajectories/` 键归 `raw_message` purpose，见 F10 第一部分决策十）；缺生产者标记（运维通道等主体维全空的调用方）按参数错误拒绝。

经验抽取默认输出 `facts: [{title, content}]` 与
`tips: [{title, condition, capability, action}]`；条件修正使用同一 tips 结构。
独立标题保存在 `system_metadata.md_title`，正文保持原有事实或条件动作文本。
兼容旧事实字符串、字符串数组和无标题做法。Portal 的经验列表项和详情返回
`title` 字符串，无有效标题时为空，由页面沿用正文派生标题。

##### 动态抽取与巩固 prompt

- metadata 的公共类型是 `dict[str, Any]`；动态 prompt 控制项的值按
  `str(value).strip()` 解释为 prompt key。调用方使用
  `system_metadata["_extract_prompt_<strategy>"] = prompt_key` 或 `system_metadata.update(...)`
  传值；不存在 `metadata.append()`。
- 在 `add` 的普通同步抽取路径中，`_extract_prompt_<strategy>` 随 `infer=true`
  进入 EXTRACT；procedural 或显式 `evolve(EXTRACT)` 同样进入 Evolver 的 EXTRACT
  路径，Extractor 本身不校验 infer。支持任意非空 strategy，每个策略调用一次；
  无动态 prompt 时回退旧 Extractor。
- `_consolidation_prompt_<strategy>` 为落盘前动态巩固 prompt 的 **key**（引用 yml `prompts` 段的命名 prompt）。运行时由 `PromptRegistry` 按 `phase=consolidate + key` 查真实文本。`DynamicEvolver` 消费；无 prompt 或输出不合法时回退规则判定（高相似且 `should_direct_noop` 为真则 NOOP，否则 ADD）。
- `_reflect_prompt_<strategy>` 为反思步 prompt 的 key（同上，`phase=reflect`）。reflect 默认 no-op，子类可覆盖 `_reflect_step`。
- LLM 输出格式由 prompt 自身约定，内核不追加固定 schema。

##### infer 上下文增强与 KV 前缀分离（增量）

- **infer=true 时 evolver 内部收集上下文**（evolve 接口不变）：`recent_originals`（最近 10 条 infer 原文，做指代消解/语境，不参与去重）+ `related_memories`（`dedup.recall` 召回 10 条相关记忆，做去重提示）。两类参考项只拼进 extractor prompt，不进提取来源；最终判定由所选 Evolver 完成：`OrchestratingEvolver` 走 `_dedup_batch`，`DynamicEvolver` 走 consolidate → reflect → 落盘。详见 F02 决策7。
- **KV key 前缀分离**：真源 key 按「是否建索引」带前缀——`/memory/{id}`（建索引记忆）、`/messages/{id}`（未建索引 infer 原文）。前缀常量与 helper 在 `common.type_def.memory`/`raw`。详见 F02 决策6。
- **engine.write infer=false 调 classify**：默认路径调 `classifier.classify` 给原文打 tier+tags（纯 LLM 抽取 episodic/semantic/procedural + tags）；infer=true 不经 classifier（extractor 产派生时自定）。详见 F02 决策9。
- **`list` 收窄并上收为 API 契约**：HTTP `/v1/list`、CLI `list` 和 MCP `memory_list`
  都通过共享契约调用 `MemoryAPI.list`。
  `KVStore.list` 只查询 `/memory/` 记忆并返回当前页与分页前总数。详见 F02 决策10与
  F01 的 list 决策。

> 接续写入：`add` 另有可选 keyword 参数 `continuity: ContinuityWrite | None = None`，给出时按可靠写入语义登记到任务，见[角色关系记忆入口 / 可靠写入](#add--batch_add-的-continuity-参数可靠写入)。

> 开关由来与"为何默认不同步、为何经 Evolver 而非独立 Extractor"的取舍见 [`docs/features/api/F02-write-infer-extract.md`](../features/api/F02-write-infer-extract.md)；add 路径流程见 [`S03-control.md`](S03-control.md)。

#### batch_add / batch_add_async

**状态：已实现**

```python
def batch_add(
    items: list[BatchWriteItem],
    scope: Scope | None = None,
    source: Modality = Modality.TEXT,
    *,
    security: RequestSecurityContext,
    tags: list[str] | None = None,
    system_metadata: dict[str, MetadataValueType] | None = None,
    user_metadata: dict[str, MetadataValueType] | None = None,
    occurred_at: datetime | None = None,
    stream_id: str = "",
    continue_on_error: bool = True,
    event_time: datetime | None = None,
) -> BatchWriteResult: ...

async def batch_add_async(...) -> BatchWriteResult: ...  # 签名同 batch_add
```

同步桥接批量写入；逐项归一化、WRITE 鉴权、space 校验与审计，结果始终按输入索引对齐。`batch_add_async` 串行保序批量写入；默认归集单项错误，`continue_on_error=False` 时后续项为 `Skipped`。顶层 `system_metadata` / `user_metadata` 作批次默认值，单项可覆盖。设计取舍见 [`F03-batch-write-api.md`](../features/api/F03-batch-write-api.md)。

接续批量写入：`BatchWriteItem.continuity` 逐项声明可靠写入，用于外部 Agent 历史快速导入，分阶段处理与逐项回执见[角色关系记忆入口 / 可靠写入](#add--batch_add-的-continuity-参数可靠写入)。

#### check_write

**状态：已实现**

```python
def check_write(
    scope: Scope,
    security: RequestSecurityContext,
    *,
    tags: list[str] | None = None,
    system_metadata: dict[str, MetadataValueType] | None = None,
    user_metadata: dict[str, MetadataValueType] | None = None,
) -> None: ...
```

Pre-flight WRITE 鉴权，不落盘。用于长耗时摄入任务入队前拒绝无权限请求，避免 DoS（队列被无权限请求占满）。镜像 `add` 的鉴权路径与 space 可写校验，但不调 `engine.write`。后台实际写入仍保留一次鉴权作防御层。

#### 本地视频准入

`supports_video_ingest() -> bool` 查询已装配的本地视频能力。可用时，显式
`pipeline=video` 必须路由到支持结构化视频输入的抽取链。

`prepare_video_ingest(uri, scope, *, security, project) -> str` 先按视频写入的 Scope
和项目鉴权，再使用已装配的本地导入策略检查 URI，返回规范化 URI。能力缺失时抛
`UnsupportedCapabilityError`。这一步只做准入，不提交任务、不写入记忆。
调用方可用规范化 URI 计算幂等键，再调用 `submit_ingest`。后台写入仍独立鉴权并验证文件。

可信宿主通过 `open_instance_overlay(path, *, instance_id)` 打开私有配置覆盖库，使用版本化读写和加密凭据能力。路径和实例身份仅由宿主提供。打开失败显式报错，不回退到临时存储。

Local 的视频插件或模型初始化失败时，仅 `VideoAssemblyError` 触发普通记忆降级。视频配置库可用时仍支持经授权的 settings 读写，返回 `recovery=true`，提示修复并重启。此时 capabilities 返回 `available=false`，不能上传或提交。基础存储、鉴权和普通模型错误直接传播。

Local Portal 视频请求与普通记忆写入使用相同的安装身份解析。绑定安装的 Operator 会话必须在每次请求时校验目标安装、凭据及项目，撤权后原会话不得继续访问目标视频。

HTTP 和 Local 的 `GET /healthz` 仅在视频摄入可用时返回 `video_ingest: true`。
Work 客户端在初始化后发现视频工具，旧服务省略该字段时保持关闭。
`POST /v1/submit_ingest` 的 `source=video`、`content=file:///…` 指向服务端文件。
Work 视频工具请求使用 `pipeline=video`，且 payload_id、source_ref 和元数据中的 payload_id
均为项目与请求 URI 的视频标识。服务按请求身份、Scope 和项目执行准入，再按项目与规范化
URI 重算这三个字段后入队。等价 URI 在同一 Scope 和项目内复用任务，查询使用相同 Scope
调用 `/v1/job_status`。通用后台摄入保留调用方标识与后台文件校验。
此路径不上传文件，也不授予额外目录权限。

#### submit_ingest

**状态：已实现**

```python
def submit_ingest(
    content: str,
    scope: Scope,
    source: Modality,
    *,
    security: RequestSecurityContext,
    payload_id: str,
    source_ref: str,
    assets: list[str] | None = None,
    tags: list[str] | None = None,
    system_metadata: dict[str, MetadataValueType] | None = None,
    user_metadata: dict[str, MetadataValueType] | None = None,
    occurred_at: datetime | None = None,
    event_time: datetime | None = None,
) -> IngestSubmission: ...
```

受鉴权的长耗时摄入入队。本层先做 WRITE 鉴权，再委托 Control 任务控制器；Access / `assemble_runtime()` 不得持有 `IngestJobController`。后台实际 `add` 仍再鉴权一次。

`occurred_at` 为消息发生时间，随任务原样交给后台 `add`，语义与 `add` 的同名参数一致（见 [F06](../features/api/F06-access-parameter-forwarding.md)）；该字段属于消息时间轴，不借 `metadata` 旁路传递。

`event_time` 为含时区的事件时间，在入队前校验（不含时区直接拒绝，不进队列），随任务原样交给后台 `add` 写入 `t_event`；不得将时间藏进 metadata，或把消息时间 `occurred_at` 当作 `t_event`。

#### search

**状态：已实现**（下列签名为当前代码）。层级过滤 / 展开 / rollup 为已设计增量，见本节末。
#### 薄封装职责

API 方法的实现顺序应保持为：

```text
transport input
  → 类型/形状校验与兼容归一化
  → 构造 PermissionContext / 内部请求对象
  → Authorizer.authorize + 审计
  → 委托 Control 算子
  → 结果适配与审计
```

API 可以复制可变参数、规范化过滤表达式、把 `Context` 拆为 `scope` 和 `RetrievalQuery`，也可以将授权路由值合并为系统过滤条件；这些属于边界适配和安全约束，不属于检索或写入算法。

API 不得在上述流程中自行执行以下逻辑：

- 记忆抽取、分类、去重、巩固和索引构建；
- 检索通道选择、召回、融合、重排和披露预算计算；
- MemoryUnit 版本、生命周期或 Storage CRUD；
- 后台任务拆分、并发策略、重试和调度实现。

管理面直接委托 `PolicyManager`、`SpaceManager` 等 Control 算子是允许的；授权管理使用同一 Authorizer 的具名 GrantStore，API 仍只承担鉴权、参数装配、调用顺序和结果适配，不实现多真源事务编排。

### search

```python
def search(
    query: str,
    context: Context,
    *,
    security: RequestSecurityContext,
    filters: FilterExpr | list[FilterClause] | dict | None = None,
    as_of: datetime | None = None,
    top_k: int = 10,
    disclosure: DisclosureLevel = DisclosureLevel.L0,
    with_trajectory: bool = False,
    hierarchy_kind: HierarchyKind | None = HierarchyKind.TIME,
    hierarchy_role: HierarchyRole | None = HierarchyRole.TIME_SPAN,
    span_start: datetime | None = None,
    span_end: datetime | None = None,
    expand_depth: int = 1,
    rollup: bool = True,
    task_id: str = "",
    anchor: MemoryRef | None = None,
    duty: str | list[str] | None = None,
    view_budget: ViewBudget | None = None,
) -> RetrievalResult | PersonalSearchResult: ...
```

混合检索：鉴权 READ→拆 Context→装配 RetrievalQuery→委托 Engine。`filters/as_of/top_k/disclosure/with_trajectory` 和 `context.extensions["max_tokens"]` 的既有处理不变。

**具名检索流程**：可通过 `context.extensions["retrieval_pipeline"]` 选择已配置的完整检索流程。固定类型范围与请求过滤条件一起应用于鉴权及召回。

按对话消息角色过滤原话通过 `filters={"system_metadata.message_role": ...}` 实现，见[对话消息角色](#对话消息角色)。

树参数的默认值直接体现在签名中，不使用内部二次补默认值。开启树功能时，省略参数
即使用 TIME/time_span、一级展开和 MaxP 上卷；显式 `expand_depth=0` 或 `rollup=False`
原样生效，即使只传其中一项。

**状态：已实现**（[F11 trajectory 统一](../features/common/F11-new-trace.md)）：
保留 with_trajectory 及返回 trajectory 步骤列表，底层使用 common.trace 的单一记录源。
with_trajectory=true 保证本次检索具备内存收集能力，即使通用 target 为 noop / log；
false 时 trajectory=[]，不阻止独立开启通用 trace。仅为 trajectory 临时收集不会自动
增加 trace 响应键或包装业务结果。该行为须同时覆盖进程内、CLI、HTTP、MCP，不能只在
接入层序列化时生成。


最近上下文经 `context.extensions["query_context"]` 传入，取值是 `list[str]` 或
`tuple[str, ...]`，顺序由调用方保证；key 不存在与空序列均表示无上下文。API 边界将其
校验并转为 `RetrievalQuery.query_context`，供支持上下文感知改写的 parser 消费；非法值
抛 `ValidationError`，且 key 移除后不进入 filters、scope、权限上下文或
`ParsedQuery.extensions`。

`hierarchy.enabled` 关闭或缺失时，在树语义校验前将 kind/role/span 清为 None、
expand_depth 清为 0、rollup 清为 False，显式树参数同样被忽略。普通过滤、as_of、
top_k、披露、Scope 与权限不变；普通召回可命中已有 Snapshot，并排除生成的 TIME 父。
基础请求/传输类型校验与鉴权仍执行，不修改调用方对象或已有树数据。

开启时，role、span、展开或上卷要求有效 kind；span 成对、按 UTC 比较、闭区间相交。
结构时间独立于事件时间和有效时间。查询全部角色须显式 `hierarchy_role=None`；
开启状态下主动使用普通查询须显式传 hierarchy_kind=None、hierarchy_role=None、expand_depth=0、rollup=False，
并省略 span。内部 SearchOptions 只是参数载体，其默认值不作为公开接口预设。

无有效 TimeSpan 时不回退到未挂树叶，也不在搜索时建树。TIME 父角色查询开启上卷及
展开时，保留父节点顺序，再按精排前的融合顺序补入已召回、归属和深度合法的后代；
不再遍历整棵子树或额外 embedding 排序，候选不足时允许少于 top_k。
跨空间先按现有规则全局选父，再按空间处理顺序依次取各空间内部保持融合原序的
后代候选，仅补入已选父节点的后代，共享预算。rollup=False 或未指定 TIME 父角色时
沿用结构 BFS，按遍历顺序返回。父子总数不超过 top_k，细则见 S04。
统一入口保留来源校验、READ 鉴权、委托资源主体、空间事实及路由谓词；跨空间按原权限
逐空间分发。请求快照不修改调用者输入，运行时插件保留身份。

HTTP/CLI 仅暴露原 search，MCP 仅暴露 memory_search；参数与 SDK 同义。

接续检索：`search` 另有可选 keyword 参数 `duty`、`task_id`、`anchor`、`view_budget`，三者（duty/task_id/anchor）均缺省时行为不变；给出任一即进入任务/职责视图路径并填充 `RetrievalResult` 的可选字段。首版不支持跨空间职责视图：`context.extensions` 带 `spaces` 键且同时给出 `duty` / `task_id` / `anchor` 时返回 `ValidationError`。见[角色关系记忆入口 / 职责检索](#search-的接续参数职责检索)。
历史进程内 handler 仅在显式提供树字段时按同一类型契约解码并转发，省略字段不补默认值。
不再提供公开 search_v2/evolve_v2 或对应 MCP 工具，不新增公开 expand。

#### list

**状态：已实现**

```python
def list(
    scope: Scope | None = None,
    *,
    security: RequestSecurityContext,
    offset: int = 0,
    limit: int = 100,
    memory_types: list[str] | None = None,
    extensions: dict[str, Any] | None = None,
    filters: FilterExpr | list[FilterClause] | dict | None = None,
) -> MemoryListResult | PersonalPage: ...
```

列出已建索引记忆：支持类型/FilterExpr 过滤、自定义参数透传和分页前精确总数；只返回 `/memory/` 真源记录。

`list` 的 `memory_types` 用于数据过滤，也参与权限路由：显式传一个或多个类型时，API 层为每个
类型分别构造 `PermissionContext(memory_type=<type>)` 并逐个执行 READ 鉴权；未传类型时先按
普通 `resource_type="memory_list"` 鉴权。两种路径随后都调用
`MemoryEngine.list_with_permission_contexts`，一次取得当前页、分页前总数及 MemoryUnit 真源
`memory_type/pipeline/tags/metadata` 权限上下文并逐条二次鉴权，避免未传过滤条件时落入
宽松 fallback，也避免权限上下文与内容来自两次分页读取。

`extensions` 为 `dict[str, Any]`，API 只复制外层字典并原样透传值；内核不得隐式调用
`str()`。权限上下文构建只解释 `Authorizer.routing_fields()` 及入口路由能力声明的路由键
（extensions 优先、filter 等值兜底，与 search 同一口径），其余扩展键对权限层不透明，
不进 `PermissionContext.metadata`；只有明确声明需要落盘或跨进程传输的扩展，才由对应
边界 adapter 使用显式 codec 序列化；未知 key 原样透传。
`filters` 与 search 共用 FilterExpr/旧 list/dict DSL 规范化语义，`memory_types` 与 filters
取 AND。`org/space/user/agent/session` 属于 Scope 隔离轴，不得出现在 filters。

接续来源过滤：启用接续时，不可用来源（配置 `enabled=false` 的连接 ∪ 项目内被隔离的连接）作为系统过滤谓词 `NOT system_metadata.continuity_connector IN {不可用连接}` 与用户 filters 取 AND 下推到 Engine，在分页与 `count` 之前生效；`list` 不得因页内含不可用来源条目而整页抛 `PermissionDeniedError`。`get` 单条命中仍返回 `PermissionDeniedError`。契约见 [S11「来源治理与列表过滤」](S11-cross-agent-continuity.md#来源治理与列表过滤)。

#### get

**状态：已实现**

```python
def get(
    unit_id: str,
    scope: Scope,
    *,
    security: RequestSecurityContext,
    as_of: datetime | None = None,
) -> MemoryUnit: ...
```

真源点读：鉴权 READ→委托 Engine。`as_of` 为空时返回该 id 对应的那一条；非空时沿 `supersedes` 版本链回溯，返回 valid 区间含 `as_of` 的那一版。不存在时抛 `NotFoundError`。
请求 ID 的预检和真源权限检查通过后，返回前还必须按实际选中 MemoryUnit 的同一快照
执行 READ 鉴权（Scope、作者和类型路由）。不能用当前版本权限代替历史版本权限，
也不能用预读权限放行同 ID 的后续内容变化。

#### update

**状态：已实现**（下列 `MemoryPatch` 字段为当前代码）。`hierarchy` 为已设计增量。

```python
def update(
    unit_id: str,
    scope: Scope,
    patch: MemoryPatch,
    *,
    security: RequestSecurityContext,
) -> MemoryUnit: ...
```

修正记忆：鉴权 UPDATE→委托 Engine。`MemoryPatch` 仅非 None 字段生效：`content` / `tier` / `tags`（整体替换）/ `system_metadata`（合并）/ `user_metadata`（合并）/ `t_valid` / `t_invalid` / `mode`。
`content` 实质改写（与旧正文不等）时，仅对写入侧由正文日期推导 `t_event` 的条目（`system_metadata` 含内核保留标记 `t_event_from_content="true"`）按 `common.time_utils` 正文绝对日期规则重推导 `temporal.t_event`（新正文无日期则置空）；显式 `event_time`、抽取器/LLM/schema 产出的时间锚保留原值；仅改非正文字段或等值传入原正文时保持原 `t_event`。

目标记录必须处于 `LifecycleState.ACTIVE`：对已 `SUPERSEDED`、`ARCHIVED` 或 `FORGOTTEN` 的记录调用 `update`（无论 `SUPERSEDE` 还是 `OVERWRITE`）在任何写入之前拒绝并抛 `ConflictError`（HTTP 409），避免从历史版本分叉出多个并存的 `ACTIVE` 现行版本或篡改已退役记录。调用方收到冲突后，可通过 `get(unit_id, scope, as_of=now)` 或刷新 `list`/`search` 取得当前有效的最新版本并重新发起修改。

Schema source 的正文更新还会同步协调同 scope 的 Schema property 与实体关联，保留
OVERWRITE/SUPERSEDE 的 ID、版本和有效期语义。接口签名与返回类型不变，`content=""`
表示替换为空正文；不修改原始对话。普通记忆、直接修改 property 和非正文更新保持原行为。
源记录继续使用 UPDATE 鉴权；派生记录的覆盖/版本修订、新增和删除分别核验 UPDATE、
WRITE 和 DELETE，并在首次业务写入前全部完成。配置失效、抽取不完整或匹配歧义报错；
提交中断返回 `PartialFailureError`，可能留下部分写入；再次操作前需检查受影响记录，
不承诺断点恢复、固定 ID 重试或原子回滚。
决策与边界见 [F08](../features/construction/F08-entity-schema-extension.md)。

**当前限制：普通记忆后补 Snapshot 暂不支持。** `update` 不重新执行摄入层的叶提示转换；
向 `system_metadata` 补写 `hierarchy_kind`、`hierarchy_role`、`hierarchy_span_start`、
`hierarchy_span_end` 不会更新真实 `MemoryUnit.hierarchy`，也不会把普通记忆变成可建树叶。
不要把这组 metadata 更新作为修复用法；结构索引保留键同样不能绕过 API 直接覆盖。

**状态：已设计、尚未实现**（`MemoryPatch.hierarchy`）

`MemoryPatch` 的既有非空字段为 `content/tier/tags/system_metadata/user_metadata/t_valid/t_invalid/mode`，目标增加：

```python
hierarchy: HierarchyPatch | None = None
```

`HierarchyPatch` 的精确类型由 S03 定义。它只允许修改指定 kind 的结构状态、span、
受控子边和稳定顺序；不得接受未校验的完整 `HierarchyRef`、裸 `parent_id` 或任意
`child_ids` 覆写。API 仅做形状校验，Engine 必须按 S03 验证同 org+space、无环、单父、
双向一致和稳定顺序后原子应用。

`SUPERSEDE` 若目标已挂树，Engine 必须把结构位置从旧 id 一致迁移到新版本 id，再把旧版本设为 `SUPERSEDED`；不得留下指向旧版本的活动结构边。`OVERWRITE` 保持 id，但层级 patch 仍须经过相同校验。

#### batch_update

**状态：已实现**（F11）

```python
def batch_update(
    selector: UpdateSelector,
    patches: list[MemoryPatch],
    *,
    security: RequestSecurityContext,
    limit: int | None = None,
    continue_on_error: bool = True,
) -> BatchUpdateResult: ...
```

批量更新记忆：鉴权 UPDATE 后由 API 层逐条编排（复用单条 `update` 的
schema prepare→逐项鉴权→commit 链路，引擎不提供整批入口）。`UpdateSelector` 各条件取
「与」，至少一项：`unit_ids` / `scope` / `tags` / `before` / `after` / `filters`。
空 selector 抛 `ValidationError`；候选只含 `ACTIVE` 状态单元（历史版本/冷数据不参与，
避免对已替代版本补丁错位）。

`patches` 长度决定模式：`len==1` 为统一 patch（所有候选应用同一个 patch）；
`len>1` 为逐条对应（必须给 `selector.unit_ids` 且 `len(unit_ids) == len(patches)`）。
逐条模式无 `unit_ids` 或数量不匹配抛 `ValidationError`；`unit_ids` 逐项对应补丁，
缺失 id 生成 `NotFoundError` 类型的 error outcome，不静默丢弃。

`limit` 覆盖 `selector.limit`：必须为正整数（`0`/负数抛 `ValidationError`，不静默忽略）。
统一 patch 模式做 post-match 截断（全量匹配后取前 N 条执行更新）；逐条模式只做下界承诺
（不小于 `len(patches)`，否则抛 `ValidationError`），不截断候选集。
`continue_on_error=True` 时单条失败不中断整批；`False` 时失败后后续标记 `Skipped`。

鉴权流程：先 trusted_context 检查（`Action.UPDATE`, `"batch_update"`），再通过
`engine.permission_contexts_for_update(selector)` 取候选 unit 权限上下文，逐条
UPDATE 鉴权；无候选时对 selector scope 做 selector 级 fallback 鉴权。每个 `MemoryPatch`
的 `system_metadata` / `user_metadata` 复用单条 `update` 的内核保留 key 与非标量校验。

设计取舍见 [`F10-batch-update-api.md`](../features/api/F10-batch-update-api.md)。

#### delete

**状态：已实现**

```python
def delete(selector: DeleteSelector, *, security: RequestSecurityContext) -> list[str]: ...
```

删除/归档/降权：鉴权 DELETE→委托 Engine。按选择器删除，条件取「与」，至少一项：`unit_ids` / `scope` / `tags` / `before` / `mode`。返回命中 id。未给 `selector.scope` 时鉴权退到根 scope。候选生命周期规则：非 `PURGE` 模式排除 `SUPERSEDED` 历史版本（流转非法）；`PURGE` 覆盖 `SUPERSEDED` 历史版本（合规硬删，新旧版本一并物理删除，不残留明文）。

#### evolve

**状态：已实现**。原 evolve 同时支持普通四种模式和显式 HIERARCHY 建树。

```python
def evolve(
    scope: Scope,
    mode: EvolveMode,
    channel: Channel = Channel.BACKGROUND,
    *,
    candidate: CandidateSource | dict | None = None,
    dreaming: bool | None = None,
    interval: int = 0,
    security: RequestSecurityContext,
    hierarchy_options: HierarchyComposeOptions | None = None,
    reuse_existing: bool = False,
) -> str | None: ...
```

触发演进：鉴权 WRITE→（三态分发）→委托 Engine 纯执行链→返回 job_id。普通模式 EXTRACT/ASSOCIATE/CONSOLIDATE/FORGET 继续使用原演进链路；HIERARCHY 使用显式建树链路。调用成功返回 job id，不表示任务已经完成。索引维护不在此（随数据面自动跟进）。

**经验 mode 的默认门控**：`EXPERIENCE_CONSOLIDATE` 对任务覆盖的各 Scope 检查有效经验 ID；
首次、有新增经验或新增有害归因时整理本轮该空间的完整有效候选。无变化时跳过模型步骤。
同一协调器内，同一目标范围的经验整理提交与在途任务互斥。定时触发遇忙跳过，Portal 重复点击复用运行状态。
个人摘要与经验整理按模式和范围分别查询近期活动。活动随运行时重建而清空，整理进度和定时登记持久化。
进度在构建层持久化，成功后推进，失败保留重试；用户删除后的作者清除不受新增门控阻断。
此规则对立即调用和 Dreaming 触发一致，不增加 evolve 参数，不改变 interval 或注册/注销语义。
默认候选覆盖该空间全部有效经验；显式候选的过滤与数量约束继续生效。实现契约见 S05。

**Dreaming 启动恢复**

单实例常驻服务启动时，内部钩子 `restore_dreaming` 仅对租约竞争每秒重试一次，
等待预算为配置租期加 5 秒（默认 35 秒）。关闭请求可中止等待。文件锁冲突、
超时和后端错误向宿主报告，未获锁时不恢复任务。在线注册、注销不执行该重试。
主备模式继续在竞争时待命。此钩子不向外部请求开放。

**dreaming 三态**（dreaming，PEP 边界——三态编排、持续授权、fan-out 逐桶裁决都在 API 层 `DreamingCoordinator`，`api/memory_api_impl/dreaming.py`；Control 层纯执行见 S03 `evolve` 行）：`dreaming=None` 立即跑（入口鉴权 + fan-out 逐桶裁决后提交一次性 EvolveJob，返回 job_id；拒绝桶仅以 `count:N` 脱敏摘要回显）；`dreaming=True` 注册定时（`interval>0` 必填，scheduler 须 `supports_recurring`；candidate 注册前 canonical 校验；注册表记录 `created_by`，驱动 Job 每 tick 复验授权与 leader 锁的持有状态，被拒或失锁即停摆）；`dreaming=False` 幂等注销（未命中返回 `None`，不退化立即跑）。注销先把注册状态持久化为 `CANCEL_REQUESTED`，再在协调器状态锁外等待 Scheduler，成功后删除；取消失败保留该状态，Driver 在 tick 开头和提交演进前按 `state + generation + job_id` 自停，重启恢复只收口而不复活。注册/注销/恢复由本实例生命周期锁串行，并只允许 leader 修改共享声明；请求落到非 leader 时抛 `RuntimeError`，不会删掉另一实例正在执行的声明。周期实例启动即竞选 leader，空注册表也持锁；恢复结果只在当前 leader 任期内幂等缓存，失锁或主动放锁后必须重扫；恢复每条记录在提交和换绑后均复验持锁状态，中途失锁立即取消本地驱动并中止恢复。空间进入持久不可写状态时，周期任务以 `space_not_writable` 停摆并移除声明。

持续授权使用注册时的可信上下文，不以 `created_by` 中的 actor 五元组代替认证。
服务端私有注册表保留原角色、认证期限、凭据复核能力、委托与可信环境快照；恢复与
每 tick 生成受控请求上下文，并重新校验凭据和委托真源，不延长认证期限。旧记录只
有 actor、或安全快照损坏时不可恢复为有效请求；详见 S10 不变量 35。

#### 显式建树参数

新增参数追加在原参数之后：`hierarchy_options=None` 指定树类型、父层链、父驻留 Scope
和构建时间区间；`reuse_existing=False` 控制复用与重建。公开入口不接收 EvolveTaskOptions
参数袋；该类型继续用于内部类型化提交。原 candidate/dreaming/interval 语义不变。

开启树功能后，HIERARCHY 要求有界时间、TIME/Snapshot 和合法父层前缀，scope 必须
精确等于 hierarchy_options.tree_home_scope。普通模式不得携带建树选项；默认画像后台周期登记可传 reuse_existing。
HIERARCHY 只做单次任务，不接受 candidate/dreaming/interval；入口保留可信上下文、
WRITE+UPDATE 授权及空间可写检查。启用逐记忆权限路由时不支持实际建树；父 metadata
不能覆盖内核保留键或路由标签。构建参数详见 S05。

关闭或缺失 hierarchy.enabled 时，忽略显式建树的 hierarchy_options/reuse_existing；HIERARCHY
返回成功跳过的 job_id，即使未提供选项或时间不完整也不做树语义校验，不读候选、不调用
建树模型。基础 mode/channel/Scope、普通参数组合和权限检查仍执行；HTTP/CLI/MCP
仍执行原有报文与字段类型解码。普通模式继续原有演进。
#### read_md_file

**状态：已实现**（F08，仅文档模式可用——非文档模式 `InMemoryEngine` 抛 `ValidationError`）。

```python
def read_md_file(
    context: Context,
    md_filename: str,
    *,
    security: RequestSecurityContext,
    line_range: tuple[int, int] | None = None,
    whole_document: bool = False,
) -> list[MemoryUnit] | dict[str, str]: ...
```

按 `md_filename`（basename：`USER.md` / `MEMORY.md` / `YYYY-MM-DD.md`）+ 行范围读 md 文件原文，返回命中的 MemoryUnit 列表。入参形态与 `search` 一致（`context: Context`）：`context.scope` 携带归属五维，`context.extensions["coords"]["project"]` 决定从哪个 project 子目录读（project 解析在 Engine 层 `project_from_context`，API 层不拆 Context）。`line_range` 为 `(start, end)` 1-based 闭区间，`None` 表示整文件，越界自动 clamp。

返回值与 `add` / `search` 同构为 `list[MemoryUnit]`——按块算 content_hash 在影子索引反查 unit_id 后取完整 MemoryUnit；`MdFileContent` 的格式转换放 provider 层。鉴权 `READ` 单段（与 `get` / `list` 同口径，F08 D5），target 是折算后的反查 scope（见下段）。返回前剥瞬态键（`coords` 等是路径解析依据，不是条目属性）。

路由装配下（`_routing_enabled()`），API 层把反查 scope 折算为空间级 `Scope(org, space)`（`md_filename → memory_class` 的 space_template 经 `principal.kernel_coords(coords, identity)` 渲染），与写入侧 `RouteDecision` 落盘形态（org+space、主体维空）对齐，避免 5 段等值反查因 space/user 两段错位静默返空。**折算出的空间级 scope 同时是鉴权（READ）与审计（`target_scope`）的 target**——与写入侧「先定落点、对落盘空间判权 + 审计」对称：调用方须对该空间有读权，空 `scope.space` 不再绕过空间轴判权，审计记录实际访问的空间而非 raw scope。路由未启用、坐标缺失或模板渲染不出时退回 raw scope，判权/审计/反查三者同轴（F08 D5.1）。

普通读取只返回 ACTIVE / ARCHIVED 块，不因正文再次出现而回显历史失效版本。

`whole_document=True` 可读取 Dreaming 派生文档。`memory_summary.md` 返回 `body` 和 `revision`，不接受行范围或编辑。普通项目使用本人 Scope 和 `extensions.coords.project`，留空表示个人摘要；共享项目和团队使用可信宿主坐标及 `extensions.collective_target=project|team`，按活动成员和来源条目权限读取。`extensions.collective_target=agent` 复用专家正文的可信上下文与读取授权，只按当前 `scope.agent` 定位，空标识和 `main_agent` 不支持。项目键沿用原有名称或 ID。缺失或来源已失效时返回空正文。

共享项目和团队摘要在生成、发布和读取时均校验当前成员资格和来源权限。仍在该维度的成员可以继续读取同账号已退出成员获准的历史贡献。退出成员失去该维度的摘要访问权。项目日记沿用原有来源坐标限制。

`user_profile.md` 使用 `whole_document=True` 读取。Context 使用明确的本人
`Scope(org, space, user)`，行范围和 Context 扩展须留空。返回 `{"body": ..., "revision": ...}`，
未生成时两个字段均为空。有效的末行关键词注释从正文中分离，作为可选字段 `keywords` 返回，词间以 ` | ` 分隔。该路径不经块索引。

普通文件读改的 `md_filename` 仅接受非空 basename；`coords.project` 和团队键仅接受
单个路径分量。拒绝 `.`、`..`、路径分隔符、盘符及控制字符，非法输入返回 `ValidationError`，
即使其归一化路径仍位于 Markdown 根目录内也不例外。

#### edit_md_file

编辑取代的旧块全部标记失效，包括同正文的重复索引记录。USER.md 共享画像编辑由 API
对同一 `(org, space, user, session)` 的各 agent Scope 逐个鉴权后，显式传递授权集合；
存储层仅在该集合内同步旧副本，普通编辑仍限定原 Scope。相同正文的多个索引记录
视为一个物理块，不同正文或路径仍要求唯一命中。
对 USER.md 的显式纠错优先于自动抽取：被编辑取代的精确正文不得由轮末抽取重新写回。
自动抽取按同一 `(org, space, user, session)` 共享画像范围汇总失效标记和可见恢复正文，
包括此前尚无记录的新 agent；不作模糊语义匹配，不跨组织、空间、用户或 session，
不限制任一合法 agent 的显式写入或再次编辑恢复原值。

**状态：已实现**（F08，仅文档模式可用——非文档模式 `InMemoryEngine` 抛 `ValidationError`）。

```python
def edit_md_file(
    context: Context,
    md_filename: str,
    old_text: str,
    new_text: str,
    *,
    security: RequestSecurityContext,
    revision: str | None = None,
) -> list[MemoryUnit] | dict[str, str]: ...
```

按 `md_filename` + `old_text` 在文件内做唯一替换，返回受影响的新 MemoryUnit 列表。语义对齐 agent-core `edit_memory`：`old_text` 在文件内必须唯一（`count > 1` 抛 `ValidationError`），不存在抛 `NotFoundError`，`replace(old, new, 1)` 精确替换一处后原子写回。`old_text` 任意文本（块内片段 / 跨多块均可），不强制对齐块边界。
落盘前须确认受影响的全部记忆块在已授权范围内，包括标题修改与会合并相邻块的分隔符修改。
未登记正文或仍有未授权的有效或普通归档同正文副本时返回 `PermissionDeniedError`，Markdown
和影子索引保持不变。同 Scope 跨块编辑及 API 已授权的共享画像集合编辑继续支持。
Dreaming 去重已移除的块仅保留历史记录，不再作为同正文副本参与文档读取、编辑和删除定位。


传入 `revision` 时按版本替换本人的 Dreaming `user_profile.md` 全文，`old_text` 传空字符串。
返回新正文和修订版本，保留后台增量游标。版本过期时返回冲突。

与 `update` 的差别：`update` 按 `unit_id` 做 SUPERSEDE/OVERWRITE（替换整个 unit.content）；本方法按文件内 `old_text` 做局部文本替换，保留文件其他部分。edit 走「继承式 SUPERSEDE」——新 unit 继承旧 unit 的元数据 + 新 id + `supersedes` 指向旧 id + 旧版标记 SUPERSEDED（F08 D4）。返回新 unit（旧版已失效，返回它会让调用方误用失效 id）。

鉴权 `WRITE` 对 `context.scope` 单段（与 `add` 同口径——edit 本质是写入新记忆，语义对齐 `add` 而非 `update`，F08 D5 / R6）。写入前置状态校验经 `_ensure_space_writable`（与 `add` 同，装配空间级判定时由 `ENTRY_RULES` 登记 `edit_md_file` 触发 `_ensure_space_state_allows`）。返回前剥瞬态键。

#### delete_md_file

```python
def delete_md_file(
    context: Context,
    md_filename: str,
    old_text: str = "",
    *,
    security: RequestSecurityContext,
    item_id: str = "",
) -> list[str]: ...
```

删除 `md_filename` 中的一个完整记忆块（标题随块删除），返回被删除的 unit_id。`old_text` 须恰好出现在一个记忆块内：未命中抛 `NotFoundError`，命中多个块抛 `ValidationError`；同一文本出现在多条记忆中时，改用 `read_md_file` 返回的 `item_id` 指定要删除的那一条，并通过标题区分；仍无法唯一定位则拒绝。必须存在授权 Scope 内的 active shadow，否则抛 `NotFoundError`，不修改文件。多行块删除全部关联单元，其他块仍使用的单元保留。仅文档模式可用。

与 `edit_md_file` 的差别：edit 是继承式 SUPERSEDE，旧块换成新块；本方法直接删除 md 块和对应的记忆单元，不保留继任版本，用于「忘记某条记忆」，且允许删到文件为空。鉴权 `DELETE` 对 `context.scope` 单段（与 `delete` 同口径），共享画像与群体文档对每个关联 scope 分别判权。

---

reuse_existing=True：纯新合格叶首次构建；完整现有树直接复用；完整旧树与新叶混合、
缺失请求父层或损坏结构拒绝隐式重建。False：备齐区间相交旧根的完整子树后重建，
可以同时包含新叶和旧叶。缺时且未挂树的叶仅跳过，保持原输入。

默认 False 不是去重开关：重复提交相同范围，即使没有新叶，也会重建相交旧树。
成功后新父使用新 ID，子边切换到新父，旧父归档并移除检索索引；权威叶内容保持。
请求区间是候选选择边界，不是严格修改边界。例如旧 Event 覆盖 09:00–10:00，
请求重建 09:10–09:20，仍须收齐该旧根的全部后代再重建，包括区间外子叶。
不相交的旧树不变；不得用更短父层链重建含更高父层的旧树。

后台增量不使用 reuse_existing：已有父边的节点不重复参与该层构建，但未挂上层的
TimeSpan/Scene 可继续生成上层。即使通过其他维护途径补齐了真实 Snapshot，历史节点
也可能因迟到或超出回看范围被跳过；不能承诺下一轮自动挂树。公开补 Snapshot 仍不支持。

### 任务面

建树与普通演进共用 job_status / job_cancel。返回 ID 不代表已完成；调用者读取任务
终态，SUCCEEDED 且 complete=true 才表示构建完成或合法复用/跳过。默认 in_process
在提交内完成；async_timer 在后台执行，需通过 job_status 等待终态。

#### job_status

**状态：已实现**

```python
def job_status(
    job_id: str,
    *,
    security: RequestSecurityContext,
    scope: Scope | None = None,
) -> JobInfo: ...
```

查询 Scheduler 或长耗时 Ingest 任务；Ingest 任务要求 target scope，API 对任务真实 Scope 执行 READ 鉴权与审计。先取任务（含其 scope），再据 `security.auth.actor` 对该 scope 判权。`JobInfo`：`id` / `channel` / `mode` / `scope` / `status`（`PENDING`/`RUNNING`/`SUCCEEDED`/`FAILED`/`CANCELLED`）/ `detail`。

#### job_cancel

**状态：已实现**

```python
def job_cancel(
    job_id: str, *, security: RequestSecurityContext, scope: Scope | None = None
) -> None: ...
```

取消演进或长耗时摄入任务，终态重复取消幂等。演进任务委托 Scheduler，原调用兼容；
`ing_` 摄入任务必须提供 target `scope`，缺失抛 ValidationError，任务不存在或 Scope
不匹配抛 NotFoundError。可信上下文校验先于任务查询，随后按任务真实 Scope 鉴权 WRITE、
记录审计并执行完整性预检，通过后才委托摄入控制器取消。

摄入排队任务取消后不执行任务体；运行中取消为协作式，当前已进入的同步分类、演进或写入
允许收尾。内置视频规约在 ASR 分片、文本/VLM 请求及应用层重试之间也有检查点，
取消后不再发送下一请求，轮询与退避等待可被唤醒；已发出的请求和 SDK 内部重试不能
保证立即终止。第三方插件未响应检查点时仍允许整个调用收尾。返回 None 表示请求已接受，不代表执行
已结束：`job_status` 在收尾期间仍返回 running，`detail.cancel_requested="true"`，
结束后返回 cancelled；真实业务错误仍返回 failed。取消不回滚写入，已知产物保留在
`detail.unit_ids`；进入写入后的取消或失败以 `partial_write="true"` 和
`retry_requires_reconciliation="true"` 保守标记可能残留，不以空 ID 推断零写入。
调用方应先核对真源并处理残留，再显式使用新 payload_id 重提；原 payload_id 自动重试
被 ConflictError 拒绝。确认未进入写入的取消任务可以复用原 payload_id 重新提交。

状态查询为纯读取，重启遗留任务只返回恢复后的 failed 投影，不在 READ/WRITE 鉴权或
审计完整性预检前持久化恢复。运行中遗留任务因无法证明零写入，即使未请求取消也要求
先核对结果，再使用新 payload_id 重提，这是对原有重启后直接重试行为的保守收紧。
后台终态写库失败时，当前进程仍报告实际执行终态及已知 ID，并在任务 error 与日志中
报告持久化失败；不能将业务已结束的任务留在 running，也不能吞掉真实业务错误。

周期任务注销或本地失锁停摆时，取消信号覆盖其已排队驱动和已关联的派生演进任务；后续演进桶不再开始。已进入的同步 Evolver 调用可以结束，取消不回滚已完成写入，也不提供存储 fencing 保证。同步调用返回后才观察到取消时，任务状态为 `CANCELLED`，但 `detail` 必须保留已返回的变更 ID，并回显 `partial_write`、`completed_groups`、`retry_requires_reconciliation`；调用方须先查询真源核对结果，不得把 CANCELLED 当作“零写入”直接全量重试。

普通记忆巩固发生异常时，任务状态仍为 `FAILED`。若此前已提交记忆变更或发布摘要，
`detail` 保留已登记的变更 ID、`consolidation_changes` 和已产生的摘要路径，以及原错误类型和消息。
回执同时标记 `partial_write="true"` 和 `retry_requires_reconciliation="true"`。
KV 真源提交成功但索引刷新失败也适用，后续巩固会先处理遗留的索引修复记录。

---

### 治理面（委托 Governor）

本面不增加新的尚未实现对外方法。不变量 16 要求三类遍历分离：树下钻由 search 的 expand_depth 参数完成，`trace` 只沿 `provenance`，`get(as_of)` 只沿 `supersedes`；不另设 `MemoryAPI.expand`。

#### inspect

**状态：已实现**

```python
def inspect(
    unit_ids: list[str], scope: Scope, *, security: RequestSecurityContext
) -> list[MemoryUnit]: ...
```

检视完整内容与治理字段（含已失效版本）。`scope` 为目标范围，本层据 `security.auth.actor` 与目标范围鉴权 READ。

#### trace

**状态：已实现**

```python
def trace(
    unit_id: str, scope: Scope, *, security: RequestSecurityContext
) -> list[MemoryUnit]: ...
```

沿 provenance 追溯演进来源链（不沿层级树、不沿 `supersedes`）。

#### audit

**状态：已实现**

```python
def audit(
    filters: dict[str, str],
    *,
    security: RequestSecurityContext,
    limit: int = 100,
) -> list[AuditEvent]: ...
```

按条件（actor/action/layer/时间段等）检索审计留痕。无具体 target scope 时以根 `Scope()` 为鉴权闸门。
当前 audit 使用独立 `Action.READ_AUDIT`，不与普通 READ 授权互认。

#### 审计完整性面（接口先行，PR3）

| 方法 | 签名 | 语义 |
|------|------|------|
| `verify_audit` | `(*, security, after_sequence=0, page_size=1000, max_samples=20, anchor_policy="if_configured") -> AuditVerificationResult` | 审计链完整性验证：按 `VERIFY_AUDIT` 执行管理面根 scope 闸门，与使用 `READ_AUDIT` 的既有 `audit` 是两个独立入口；provider 与专用 `audit_verify_guard` 成对注入，全量验证占独立并发槽，耗尽抛 `RateLimitedError`；此时授权事件保持 `decision=allow`，沿用 `workload_guard=exhausted` 明细区分容量准入失败与鉴权拒绝。guard 准入后必须先记录验证尝试再调用 provider，使 provider 抛出的完整性异常仍可追溯发起者与发生时间。输入只允许服务端验证参数，不接受调用方传入 expected digest / key / proof。`after_sequence=N` 必须从同一稳定快照读取并验证第 N 条 checkpoint proof，扫描固定截至快照链头；并发追加留到下一次，checkpoint/序号缺口/截断导致 `incomplete`，不得从 genesis 盲接。`page_size` / `max_samples` 截到服务端可信 `globals.audit_verify_max_page_size` / `globals.audit_verify_max_samples`，装配只接受真正的整数（拒绝 `bool` 和字符串），非法类型、范围或超过硬上限统一抛 `ValidationError`；PEP 再保证返回 samples 不超过有效上限。`truncated` 只表示样本列表截断，`high_water_mark` 是本次连续成功验证到的最高 sequence。未装配 provider 时诚实返回 `unsupported`，不降级成 clean。HTTP 在认证中间件产出可信 `security` 后以同名 `/v1/verify_audit` 暴露并递归序列化原返回值；CLI 以同名 `verify_audit` 命令暴露；MCP 以 `memory_verify_audit` 工具暴露同一冻结契约（见 S10 审计完整性契约） |

---

### 授权面（委托 Authorizer / GrantStore）

本面对外方法与下列契约一致，无额外尚未实现的 MemoryAPI。MemoryAPI 是唯一 PEP，
判定委托 Authorizer，授权状态读写使用其具名 GrantStore；旧 PermissionManager
不进入生产授权路径。

#### grant

**状态：已实现**

```python
def grant(grant: Grant, *, security: RequestSecurityContext) -> Grant: ...
```

新增跨 scope 授权。`security.auth.actor` 须有权再授权 `grant.grantor` 范围，按 SHARE
鉴权并执行授予上界检查。正常路径返回带服务端生成 `grant_id` 的安全域 Grant，授权
写入与实际 Authorizer 判定同源的 GrantStore；不得双写旧 PermissionManager。

#### revoke

**状态：已实现**

```python
def revoke(grant: Grant, *, security: RequestSecurityContext) -> None: ...
```

回收授权（幂等）。按 `grant_id` 读取真实授权目标并执行 REVOKE_SHARE 鉴权，撤销须
原子绑定已鉴权的真实 grantor；不得信任请求中自述的 grantor。缺失 ID 拒绝，未知 ID
幂等无副作用，撤销状态单调，重复调用不改变原撤销时间。公共签名保持不变。

---

### Space 管理面（委托 SpaceManager）

#### create_space

**状态：已实现**

```python
def create_space(spec: SpaceSpec, *, security: RequestSecurityContext) -> SpaceInfo: ...
```

创建全局唯一 space id；以 `Scope(org=spec.org)` 做 WRITE 鉴权，成功后记录目标 space 审计。`SpaceSpec`：`org` / `space` / `display_name` / `principal_path` / `policy` / `metadata`。

#### get_space

**状态：已实现**

```python
def get_space(org: str, space: str, *, security: RequestSecurityContext) -> SpaceInfo: ...
```

读取单个 space 的基础信息与策略。

#### list_spaces

**状态：已实现**

```python
def list_spaces(
    org: str,
    *,
    security: RequestSecurityContext,
    status: SpaceStatus | None = None,
    limit: int = 100,
    cursor: str | None = None,
) -> list[SpaceInfo]: ...
```

列出 org 下 spaces；以 `Scope(org=org)` 做 READ 鉴权。

#### update_space

**状态：已实现**

```python
def update_space(
    org: str, space: str, patch: SpacePatch, *, security: RequestSecurityContext
) -> SpaceInfo: ...
```

修改 display name、status、principal_path、policy 或 metadata。`SpacePatch` 仅非 None 生效。

#### archive_space

**状态：已实现**

```python
def archive_space(org: str, space: str, *, security: RequestSecurityContext) -> SpaceInfo: ...
```

归档 space；已归档 space 的 `add/update/evolve` 会被拒绝。读取与导出保留。

#### delete_space

**状态：已实现**（当前只支持 `PURGE`）

```python
def delete_space(
    org: str,
    space: str,
    *,
    security: RequestSecurityContext,
    mode: DeleteMode = DeleteMode.PURGE,
) -> SpaceDeleteResult: ...
```

删除 space；当前只支持 PURGE。API 鉴权后调用 `SpaceLifecycleService`：先经 Engine 清该 `org + space` 下全部 user/agent/session 子 Scope 的 `/memory/` 真源与索引，再委托 SpaceManager 清 KV/messages/metadata，并汇总 `deleted_counts`。API 随后使 membership 缓存失效并记录入口审计。

**状态：已设计、尚未实现**（`mode` 取 `FORGET` / `ARCHIVE` / `DOWNWEIGHT`）。方法本身已落地，其它 `DeleteMode` 尚未实现。

#### export_space

**状态：已实现**

```python
def export_space(
    org: str,
    space: str,
    *,
    security: RequestSecurityContext,
    include_audit: bool = True,
) -> str: ...
```

创建导出记录并返回 export id。

#### space_usage

**状态：已实现**（当前统计侧重 memory/message 数量与 KV bytes）

```python
def space_usage(org: str, space: str, *, security: RequestSecurityContext) -> SpaceUsage: ...
```

查询 space 级 memory/message/KV bytes 用量。

**状态：已设计、尚未实现**（返回字段未补齐）：`SpaceUsage.index_count` / `audit_count` 待专用后端补齐（见 S03）。

#### get_space_policy

**状态：已实现**

```python
def get_space_policy(org: str, space: str, *, security: RequestSecurityContext) -> SpacePolicy: ...
```

读取 space policy。

#### set_space_policy

**状态：已实现**

```python
def set_space_policy(
    org: str, space: str, policy: SpacePolicy, *, security: RequestSecurityContext
) -> SpacePolicy: ...
```

替换 space policy，并同步主体路径。

#### list_space_members

**状态：已实现**

```python
def list_space_members(
    org: str, space: str, *, security: RequestSecurityContext
) -> list[SpaceMember]: ...
```

列出 space 成员与角色。

#### add_space_member

**状态：已实现**

```python
def add_space_member(
    org: str, space: str, member: SpaceMember, *, security: RequestSecurityContext
) -> None: ...
```

添加或更新成员角色。

#### remove_space_member

**状态：已实现**

```python
def remove_space_member(
    org: str, space: str, member: Scope, *, security: RequestSecurityContext
) -> None: ...
```

移除成员。

---

### 运行时策略面（直达 PolicyManager，不经 Engine）

`hierarchy.enabled` 已作为运行时策略键用于 Snapshot 接入及显式建树；自定义策略表必须预先声明该键才能 admin_set。该开关也控制树查询及接口默认预设；hierarchy.auto_derive 默认关闭，开启后须经 Runtime 显式注册周期任务；ensure 尚未交付。admin_set 不扩展为任意配置树，详见 S08。

#### admin_get

**状态：已实现**

```python
def admin_get(key: str, *, security: RequestSecurityContext) -> str: ...
```

读策略（直达 PolicyManager）。管理面以根 `Scope()` 的 ADMINISTER_SYSTEM 鉴权，需 ROOT。

#### admin_set

**状态：已实现**

```python
def admin_set(key: str, value: str, *, security: RequestSecurityContext) -> None: ...
```

写策略（直达 PolicyManager）；根 `Scope()` 的 ADMINISTER_SYSTEM 鉴权，需 ROOT；
键未知或不可变抛 `PolicyError`。

#### admin_all

**状态：已实现**

```python
def admin_all(*, security: RequestSecurityContext) -> dict[str, str]: ...
```

列全部策略（直达 PolicyManager）；根 `Scope()` 的 ADMINISTER_SYSTEM 鉴权，需 ROOT。

## 数据结构

### Scope —— 目标范围 vs 调用方身份（`common/type_def`）

`org > space > user/agent > session` 五维归属，同时支撑隔离与共享。各维默认 `""`。API 里目标范围与调用方身份是**两个不同语义**的位置（勿混淆）：

- **目标范围（target）**：操作作用于「谁的」记忆——`scope` 参数（或 `Context.scope` / `DeleteSelector.scope`），类型 `Scope`。
- **调用方身份（actor）**：「谁」在发起调用——不再由调用方以 `Scope` 直传，而是取自必填 `security: RequestSecurityContext` 的 `security.auth.actor`；除 `check_write` 保留第二位置参数兼容外，其余方法要求具名传入。

`space` 是全局唯一的逻辑隔离标识，`org` 表示其归属组织并继续参与权限边界；不同 org
不能创建相同的非空 space id。空 `space` 只表示兼容旧数据/单租户默认域，不参与 Space
资源注册，也不表示跨全部 space。`space` 为 keyword-only 字段，旧四段位置参数顺序仍是
`org/user/agent/session`。

### RequestSecurityContext（安全输入，`common/security/types.py`）

一次请求的可信身份绑定，是 `MemoryAPI` 所有公开方法的唯一安全输入（keyword-only 必填）。

| 字段 | 类型 | 语义 |
|------|------|------|
| `auth` | AuthContext | 认证产出；`auth.actor` 即调用方身份 Scope |
| `request_id` | str | 服务端生成，进审计与日志关联，不参与授权判定，调用方不可指定 |
| `peer` | str | 传输层对端地址（不采信 `X-Forwarded-For` 一类自述 header） |
| `surface` | Surface | 接入形态（HTTP/MCP/CLI/SDK/INTERNAL），由适配层写入 |
| `started_at` | datetime | 服务端时钟（带时区），授权时效判定的 now 由它派生 |
| `attributes` | Mapping[str, str] | 只读；只由系统组件写入，业务 payload 不得注入 |

便捷属性 `security.actor` 等价于 `security.auth.actor`。构造收在
`common.security.request_context`（见不变量 14），实例携带来源绑定，
`has_valid_origin()` 可校验其是否出自受控入口。

### Context（`common/type_def/context.py`）

| 字段 | 类型 | 默认 | 语义 |
|------|------|------|------|
| `scope` | Scope | 空 Scope | 检索目标范围（多租户隔离） |
| `extensions` | dict[str, Any] | `{}` | 调用方自定义透传配置，值原样透传；约定 key `"max_tokens"` 表示自适应披露 token 预算，由 API 边界解析为 `RetrievalQuery.max_tokens` |

> `extensions["max_tokens"]` 是 API 边界解释的约定 key，解析后从透传 extensions 中移除；无此 key 或空串时披露阶段使用默认策略。

### MemoryUnit / Segment（读取类方法返回，`common/type_def/memory.py`）

| 字段 | 类型 | 语义 |
|------|------|------|
| `id` | str | Scope 内唯一 id（每条记忆/每个版本各一） |
| `scope` | Scope | 归属（unit 级单一 owner，隔离/存储命名空间键） |
| `tier` | MemoryTier | 认知角色分类 |
| `segments` | list[Segment] | 多段内容投影（每段 = content + assets + source） |
| `source_ref` | str | 来源引用（RawPayload id / 会话 id，可溯源） |
| `temporal` | Temporal | 时间：`t_event`/`t_ingest`/`t_valid`/`t_invalid`/`t_message`；`occurred_at` 进入消息时间 `t_message` |
| `provenance` | list[str] | 演进血缘（多→一合成）：由哪些 unit 提取/升华/合并而来 |
| `supersedes` | str | 版本链（一→一更替）：本版本取代的上一版 id；空表示首版 |
| `tags` | list[str] | 标签（检索前置过滤用） |
| `system_metadata` | dict[str, MetadataValueType] | 系统扩展字段（infer / procedural / pipeline / prompt key 等） |
| `user_metadata` | dict[str, MetadataValueType] | 用户业务元数据；保留 JSON 标量原生类型，也可使用字符串数组 |
| `lifecycle` | LifecycleState | 生命周期状态 |
| `hierarchy` | HierarchyRef | 已实现：树结构，空值兼容普通记忆；细节见 S07 |

`Segment`：`content`（可治理文本/结构投影，索引与检索对象）、`assets`（本段原模态资产引用）、`source`（本段来源 Modality）。便捷只读折叠属性：`unit.content`（各段换行连接）、`unit.assets`（各段扁平合并）、`unit.source`（首段模态）——返回新对象，勿就地 `append`。

`ContentLayers` 的 L0/L1 是同一 unit 的披露层，不是多模态粒度，也不是 TIME 父子结构。

`MetadataValueType = str | int | float | bool | None | list[str]`。写入和更新边界对 metadata 执行以下约束：

- 接受 JSON 标量（string / number / boolean / null）和字符串数组；
- 不把业务值统一转换为字符串，真源与索引保留原生类型；
- 拒绝 `unit_id`、`tier`、`lifecycle`、`tags`、时间字段等系统保留 key；
- 不接受嵌套 object 或非字符串数组。

### MemoryPatch / UpdateMode（update，`control/types.py`）

`MemoryPatch` 仅**非 None** 字段生效：`content` / `tier` / `tags`（整体替换）/
`system_metadata`（合并）/ `user_metadata`（合并）/ `t_valid` / `t_invalid` / `mode`。目标增加
`hierarchy: HierarchyPatch | None = None`（**状态：已设计、尚未实现**）；其精确类型及结构事务校验见 S03。

`UpdateMode`：`SUPERSEDE`（默认、非破坏式，新 id 新版本 + 旧版标 superseded）/
`OVERWRITE`（原地覆写、同 id，旧内容仅留审计）。

### DeleteSelector / DeleteMode（delete，`control/types.py`）

`DeleteSelector` 各条件取「与」，至少给一项：`unit_ids` / `scope`（鉴权依据）/ `tags`（命中任一）/ `before`（`t_event` 早于此）/ `expected_digests`（单元 ID → 预期内容摘要，非空时摘要不一致的单元不匹配）/ `mode`。`expected_digests` 的目的不是替代鉴权，而是给同步判删提供“检查与删除同一条件”的入口；`supports_conditional_delete()` 为 False 的后端不得承诺该原子性。候选生命周期规则：非 `PURGE` 模式排除 `SUPERSEDED` 历史版本（FORGET/ARCHIVE 流转非法，`SUPERSEDED→ARCHIVED` 禁止）；`PURGE` 物理删除覆盖 `SUPERSEDED` 历史版本——合规硬删不残留明文，新旧版本一并删除。

`DeleteMode`：`FORGET`（标记遗忘，可恢复，默认）/ `ARCHIVE`（归档转冷）/ `DOWNWEIGHT`（保持 active 仅降权）/ `PURGE`（物理删真源与索引，合规硬删，不可恢复，含 `SUPERSEDED` 历史版本）。

### UpdateSelector / BatchUpdateOutcome / BatchUpdateResult（batch_update，`control/types.py`）

`UpdateSelector` 与 `DeleteSelector` 结构相同（`unit_ids` / `scope` / `tags` / `before` / `after` / `filters`），但**不携带 `mode`**——批量更新的版本语义由各 `MemoryPatch.mode` 逐条决定。新增 `after` 字段（`DeleteSelector` 没有），支持「只更新某时间段之后的消息」。`limit` 必须为正整数（`0`/负数抛 `ValidationError`）：统一 patch 模式做 post-match 截断（全量匹配后取前 N 条执行更新），逐条模式只做下界承诺（不小于 `len(patches)`），不截断候选集。各条件取「与」，至少给出一项；候选只含 `ACTIVE` 状态单元。

`BatchUpdateOutcome` 包含候选索引、`unit_id`、成功时的 `updated_unit` 或失败时的 `error` / `error_type`。`BatchUpdateResult.outcomes` 与候选顺序对齐。

### FilterExpr / FilterClause / FilterGroup（search 前置过滤，`common/type_def`）

`FilterExpr = FilterClause | FilterGroup`。单条 `FilterClause` 表示字段比较；
`FilterGroup` 用 `AND` / `OR` / `NOT` 递归组合子表达式。旧
`list[FilterClause]` 兼容为隐式 `AND`，dict DSL 可在 API / SDK 边界写成：

```python
{
    "AND": [
        {"user_metadata.project": {"in": ["alpha", "beta"]}},
        {"user_metadata.priority": {"gte": 8}},
        {"NOT": {"user_metadata.archived": True}},
    ]
}
```

`FilterOp`：`EQ`/`NE`/`IN`/`NOT_IN`/`GT`/`GTE`/`LT`/`LTE`/`CONTAINS`。
scope 不走 filters。metadata 比较严格保留类型：number、string、boolean 不互相转换；
`int` / 有限 `float` 属于同一数值类别。当前不维护中央 metadata schema，同一业务 key
的写入和查询类型应由调用方保持一致。

### MemoryListResult（list 返回，`control/types.py`）

- `items: list[MemoryUnit]`：当前分页结果。
- `count: int`：同一 Scope 和过滤条件下的分页前精确总数，不受 offset/limit 影响。

### BatchWriteItem / BatchWriteOutcome / BatchWriteResult（batch_add，`control/types.py`）

- `BatchWriteItem` 表达单项内容与可选 scope/source/tags/`system_metadata`/`user_metadata`/occurred_at/`event_time` 覆盖；`event_time` 未给时沿用批级缺省值，不含时区的单项按 `ValidationError` 归集，不影响其他项；`stream_id`、`sequence`、`idempotency_key` 首版仅用于调度和回显，不写入真源。
- `BatchWriteOutcome` 包含输入索引、归一化 item、该项产生的 `units` 与可归集的 `error` / `error_type`；成功且 units 为空仍是成功。Engine 的非领域异常也必须归集为 `InternalError`，不能使整批 HTTP 请求退化为 500。
- `BatchWriteResult.outcomes` 与输入严格一一对应。相同 `(Scope, stream_id)` 的非空 `sequence` 不得重复；接口不自动重排。
- 内部字段：`BatchWriteItem.source_ref` 只由接续批量写入在内部设置（`source_locator` → `MemoryUnit.source_ref`）；公开调用方传非空值即 `ValidationError`。
- 接续：`BatchWriteItem.continuity: ContinuityWrite | None`；`BatchWriteOutcome` 新增 `operation_id: str = ""` 与 `continuity_status: str = ""`（committed / partial / unknown / rejected；未带 continuity 的项为空；`continue_on_error=False` 时失败项之后未执行的项也为空，以 `error_type="Skipped"` 标识，可原样重放）。

### DisclosureLevel / RetrievalResult（search 返回，`retrieval/types.py`）

`DisclosureLevel`：`L0`（摘要）/ `L1`（片段）/ `L2`（全文）/ `ADAPTIVE`（按 `max_tokens` 预算自动选层级）。

`RetrievalResult`：
- `items: list[RetrievedItem]` —— 每项 `unit_id` / `score`（融合/重排后最终分）/ `abstract` / `overview` / `content`（三层内容）/ `user_metadata` / `system_metadata` / `level`（实际披露层级）。
- 接续可选字段（仅给出 duty/task_id/anchor 时填充，否则为 null）：`paths: list[RelationPath] | None`、`gaps: list[Gap] | None`、`view_meta: ViewMeta | None`；`RetrievedItem.view: ViewAnnotation | None`。字段定义见 S11。
- `trajectory: list[TrajectoryStep]` —— `with_trajectory=False` 时为空列表，True 时填充步骤。每步 `stage`（parse/recall/fuse/recheck/rerank/resolve/threshold/secondary_rank/disclose）/ `channel`（召回通道，非召回步为 None）/ `candidate_count` / `cost_ms` / `detail`。
- `errors: list[ChannelError]` —— 部分通道错误，不依赖 with_trajectory。

**状态：已实现**（F11）：trajectory 由受限 trace 记录投影，字段类型不变。
默认节点上限 128、字符串值截断 256 字符，深度限制 4；服务端
`globals.trace_max_nodes` / `trace_max_value_chars` / `trace_max_depth` 可分别设 null
取消对应限制，完整配置契约见 S07。节点丢弃时，trajectory 末尾增加一个
`stage="trace_truncated"` 步骤，其 channel=None、candidate_count=0、cost_ms=0，
detail 为 `{"reason":"max_nodes","dropped":"N"}`，N 为本次检索捕获区间丢弃的节点数。
此步骤不占预算；字符串截断保留 `...[truncated]` 标记。默认轨迹不再承诺无损完整返回。

### Channel / EvolveMode / JobInfo（evolve / 任务，`control/types.py`）

- `Channel`：`HOT`（在线低时延）/ `BACKGROUND`（离线异步，默认）。
- 独立常驻服务与 Swarm 共用文档摘要的周期配置和登记契约。固定个人身份在服务启动认证后登记，按请求认证的用户在首次成功使用后登记。相同组织、空间、用户和周期复用已有的摘要任务。
- 画像生成复用 `evolve(MEMORY_CONSOLIDATE)`。默认后台周期登记传 `dreaming=True, reuse_existing=True`，复用同一用户、相同周期的已有任务。生成、读取与手动编辑均绑定认证用户，生成对来源范围逐一鉴权。缺少画像存储能力时，画像的读取和编辑抛 `UnsupportedCapabilityError`。巩固的执行和登记依靠各模式的数据面能力。支持画像但尚无文件时，读取返回空正文和空版本号。Portal 读取响应在不可用时返回 `available: false` 与原因。
- `MEMORY_CONSOLIDATE` 整理已授权的普通长期记忆。用户任务可在授权范围内跨会话。支持画像的文档模式在短事实写回后更新该用户画像。默认索引复用同一模式入口，要求 KV 提供原子批量条件写入，任务回执只含条目结果。项目或团队任务依赖可信宿主绑定及活动成员关系，Agent 任务绑定当前 Agent。群体长期文档按落点及共享标记聚类，群体日记另按来源坐标和文档日期隔离。默认选材生成的 Markdown 摘要按目标目录汇集可读证据，个人画像覆盖同一 `org/space/user` 的可读来源，可跨项目、团队、Agent 和会话。群体项目、团队和 Agent 分别汇总本目录的可读记忆。本人在文档模式下发起默认整理时，也会按在籍成员关系为同账号项目和团队各发布一份长期摘要，取材限对应的 `MEMORY.md`。根摘要仅汇总根目录的长期记忆和日记。同一团队跨项目共用一份摘要，同一 Agent 跨团队共用一份摘要。项目、团队和 Agent 任务不产生个人画像。显式 `candidate` 指定本次种子，持久簇候选仍受相同维护范围约束；显式任务保留默认增量游标。默认任务在条目写回和画像发布成功后分别确认处理进度。候选对因有效起点不同或 Markdown 块定位不明确而暂缓时，任务可继续处理其他候选，并回显 deferred_ids。
- 跨会话变更通过 `consolidation_changes` 回显保留条目与退役条目的完整 Scope 和 ID。
  `archived_ids`、`deferred_ids`、`summary_paths` 和 `consolidation_changes` 使用 JSON 数组。 `participating_count` 统计实际进入巩固的有效种子和参与比较的历史条目，按 Scope 与 ID 去重。 `profile_updated` 标识本轮是否实际写入画像。合作式取消返回
  `CANCELLED`，并保留已提交的条目变更、已发布的摘要路径及部分写入和重试对账标志。
- 个人巩固按已认证本人、组织和空间复核本人的未共享团队和项目条目，并继续执行单条读写授权。群体日记仍要求可信群体上下文。旧游标跳过的条目由本人文档任务按批补扫。
- 同一轮先完成所有目标的条目巩固与条件写回，再读取有效输入，并发生成相互独立的目录摘要及适用的个人画像。条目阶段成功后即确认条目进度。后续文档失败或取消不回退该进度，已发布的文档及其回执保留，下一轮按输入变化及画像游标各自补做。
- 文档模式用默认选材执行时，可在对应个人、项目、团队或 Agent 的 `MEMORY.md` 旁发布 `memory_summary.md`，任务通过 `summary_paths` 返回已生成或有效复用的摘要路径。涉及共享目标时必须通过成员及条目权限检查。指定 `candidate` 的任务保留指定选材范围。关闭文档模式时不产出 Markdown 摘要。
- Portal 跨轮的条目整理历史来自受保护的 `dreaming_history`，写入与该对记忆一起提交。浏览器的 `dreaming_activity` 和 `job_status` 只查看当前用户的整理任务，关系涉及的记录必须通过个人记录读取校验，权限不足的端点不会返回给变化面板。agent-memory 的 Portal 入口继续接受 `profile-summary`、`profile-summary-edit` 和 `dreaming-activity` 原路径，并沿用相同的会话校验。
- `EvolveMode`：`EXTRACT`（抽取低抽象事实）/ `ASSOCIATE`（关联分析）/ `CONSOLIDATE`（升华画像）/ `EXPERIENCE_CONSOLIDATE`（有新增才整理经验）/ `CONFLICT_CONSOLIDATE`（属性冲突巩固）/ `FORGET`（遗忘/清理）。`HIERARCHY`（显式建树/区间替换，经 evolve(mode=HIERARCHY)）。
- `JobInfo`（`job_status` 返回）：`id` / `channel` / `mode` / `scope` / `status`（`JobStatus`：PENDING/RUNNING/SUCCEEDED/FAILED/CANCELLED）/ `detail`。

### Modality / MemoryTier / LifecycleState（`common/type_def/memory.py`）

- `Modality`：`TEXT`/`IMAGE`/`AUDIO`/`VIDEO`/`CODE`/`DOCUMENT`（多模态来源在接入层规约为 content 文本投影 + assets 原模态资产）。
- `MemoryTier`：`WORKING`/`CORE`/`EPISODIC`/`SEMANTIC`/`PROCEDURAL`/`ARCHIVAL`。
- `LifecycleState`：`ACTIVE`（默认可召回）/ `SUPERSEDED`（被新版取代）/ `ARCHIVED`（归档转冷，不默认召回）/ `FORGOTTEN`（遗忘，无继任者）。

### Grant / Action（授权，`common/security/types.py`）

`Grant`（frozen）：`grantor`（授权方 scope）/ `grantee`（被授权方 scope）/
`actions: frozenset[Action]` / `expires_at`（None 为长期）/ `grant_id`（授权的稳定标识，
构造时默认为空，由服务端生成）/ `revoked`；`is_active(*, now)` 判定时效。
为兼容既有 `jiuwen_memory.api.Grant` 调用方，构造器继续接受不含 `grant_id` 的旧参数形状，
并在构造边界把 `list[Action]` 等动作迭代归一为 `frozenset[Action]`；非 `Action` 成员立即
抛 `TypeError`。`Action`：`READ`/`WRITE`/`UPDATE`/`DELETE`/`SHARE`/
`REVOKE_SHARE`/`MANAGE_PRINCIPAL`/`MANAGE_SPACE`/`MANAGE_POLICY`/`READ_AUDIT`/
`VERIFY_AUDIT`/`MIGRATE_MEMORY`/`ADMINISTER_SYSTEM`。

`control/types.py` 为兼容既有内部与仓外导入路径，再导出同一个安全域 `Grant`/`Action`
对象，不再维护第二套字段或枚举；API 将服务端生成 ID 的 `Grant` 写入与 Authorizer
同源的 GrantStore，不会裁掉 `grant_id` / `revoked`。唯一 PDP `Authorizer` 执行完整
角色闸门；普通 Grant 不得越过管理面角色闸门，旧 PermissionManager 不参与生产判定。

### Space 数据结构（`control/types.py`）

- `PrincipalPath`：`USER_AGENT` / `AGENT_USER`，决定 space 内 owner-cover 字段顺序。
- `SpaceStatus`：`ACTIVE` / `FROZEN` / `ARCHIVED` / `DELETING` / `DELETED`。
- `SpacePolicy`：`require_space` / `principal_path` / `storage_isolation_strategy` / `retention` / `quotas` / `index_profiles` / `pipeline_profiles`。
- `SpaceSpec`：`org` / `space` / `display_name` / `principal_path` / `policy` / `metadata` / `owner`。
- `SpaceInfo`：`org` / `space` / `display_name` / `status` / `principal_path` / `policy` / `metadata` / `created_at` / `archived_at` / `owners`。
- `SpacePatch`：`display_name` / `status` / `principal_path` / `policy` / `metadata`。
- `SpaceMember`：`scope` / `role` / `content_role` / `governance_role` / `created_at` / `expires_at`；旧 `role` 只用于存量读取兼容，实际判权使用内容轴与治理轴。
- `SpaceUsage`：`org` / `space` / `memory_count` / `message_count` / `index_count` / `storage_bytes` / `audit_count`。当前实现填充 memory/message 数量与 KV bytes；`index_count` / `audit_count` **状态：已设计、尚未实现**。
- `SpaceDeleteResult`：`org` / `space` / `deleted_counts` / `status` / `audit_event_id`。

`SpaceFacts`（frozen）承载 `org` / `space` / `info` / `members`，作为一次调用内的空间事实快照。
`SpaceSpec.owner` 是归属主体而非认证 actor；身份仍只来自可信上下文。见
[F07-collective-memory-design.md](../features/control/F07-collective-memory-design.md)「空间数据结构变更」。

### AuditEvent（audit 返回，`common/type_def/audit.py`）

`id` / `actor`（操作者 Scope）/ `target`（目标 Scope）/ `action` / `target_id` / `layer`（产生事件的层）/ `occurred_at` / `detail`。`detail` 常见约定包括 `permission_check`、`permission_reason`、`job_id`、`before_unit_id` / `after_unit_id`、`before_unit_ids` / `after_unit_ids`；其中 `before_unit_*` / `after_unit_*` 仅表示记忆单元 id，不用于调度任务 id。审计查询支持 `actor_*` 与 `target_*` scope 字段过滤。

`search/get/inspect/trace` 使用 READ，`add/evolve` 使用 WRITE，`update` 使用 UPDATE，`delete` 使用 DELETE，`grant` 使用 SHARE、`revoke` 使用 REVOKE_SHARE。未限定 target scope 的 delete 和全局管理操作退到根 scope 闸门。

## 错误语义

| 异常 | 触发场景 |
|------|----------|
| `PermissionDeniedError` | 鉴权不通过（`security.auth.actor` 对 target scope 无相应 Action 权限） |
| `NotFoundError` | `get`、`update` 目标在已鉴权 scope 内不可见 |
| `ValidationError` | 入参非法（如 `search` 的 `top_k <= 0`；`add`/`batch_add` 的 `content` 非 `str`、空串或纯空白；目标层级的 span、深度、预算、options 或 patch 形状非法） |
| `UnsupportedCapabilityError` | 请求的 `source` 模态不在当前 Normalizer 声明的能力集合内；在规约、落盘和建索引前失败 |
| `PolicyError` | `admin_set` 的键未知或为不可变配置；树开关关闭时忽略树参数，不因此抛 PolicyError |
| `ConflictError` | 写入冲突（如 id 重复）或目标结构前置条件与当前状态冲突 |
| `LockTimeoutError` | 等待写锁超过配置的有界等待时间 |
| `WriteIncompleteError` | `PartialFailureError` 子类，HTTP 409。带 `continuity` 的 `add` 回执停在 unknown / partial；携带 `operation_id`、`status`、`refs`、`retry_action` |
| `BackendError` / `HealthCheckError` | 后端故障 / 健康探测失败 |

`LockTimeoutError` 由 `jiuwen_memory.api` 重导出，复用内核原异常类型，
供 SDK 和 Adapter 捕获；调用方不需要依赖内部锁模块。
HTTP/CLI 的共享错误映射保留 HTTP 400 以兼容既有调用方，但显式标记 `retryable: true`，只返回固定安全提示，
不暴露锁键或租户坐标。此标志不自动重放写入：批量部分完成及结果未知仍按原有恢复契约处理，
`WriteIncompleteError` 保持不可直接重试。
上述固定提示和重试标记仅适用于 HTTP/CLI 共享错误映射；MCP 与 legacy 的旧错误输出路径不属于本次修复范围。
记忆写入不保证幂等，调用方不得仅根据 `retryable: true` 盲目重放写入；应先确认实际写入状态，
并遵循相应操作的去重或恢复契约。

JiuwenSwarm 普通记忆写入工具沿用 `{"error": ...}` 返回失败，区分写锁等待超时、
HTTP 请求超时和连接失败。HTTP 超时仅表示结果未确认，不能据此断言未落库；
错误提示不包含底层连接、凭据或锁键。读取接口的降级及内核异常契约保持不变。

## 鉴权流程

```
接入层 → authenticated(...) / internal_context(...) → security: RequestSecurityContext
调用方 → MemoryAPI.method(scope=target, security=security)
  → actor = security.auth.actor
  → resource = ResourceDescriptor(scope=scope, action=<对应动作>, ...)
  → Authorizer.authorize(auth=security.auth, resource=resource, environment=environment)
    # list/get/update/delete/inspect/trace 的已有资源上下文来自真源和已鉴权 target scope
    → 通过 → 委托 Engine/Governor/PolicyManager（仅传 scope，不传 security）
    → 拒绝 → 抛 PermissionDeniedError
  → 落审计事件（含 actor + action + target_id + 时间）
```

判定使用服务端构造的 `AuthorizationEnvironment`，旧 PermissionManager 不参与生产判定。
当前能力见 [F04 安全能力总纲](../features/common/F04-security-interfaces-and-encryption.md)，
公开能力扩展与资源所有权见 [S10 安全规约](S10-security.md)。assemble 返回的 API
可通过独立 CloseableSecurityCapability 关闭其 MemoryRuntime；冻结的 MemoryAPI
抽象方法集合不变。多个运行时包装共享资源时，在装配期显式共享安全生命周期根。
Runtime 的 `close(wait=False)` 封闭准入并由单个收尾线程完成后台等待和资源释放；后续
`close(wait=True)` 等待同一次清理尝试，并报告其异常，重复等待不重复执行清理。
停止文件监听的同步屏障仍可等待已进入数据面的 watcher 工作；摄入和调度任务及其
状态写入结束后，才释放 dreaming 锁、回收自有 loop，最后关闭 shadow 与安全依赖。
共享 SecurityRuntime 直接关闭也执行同一后台停止屏障，不 join 可能等待资源根锁的
收尾线程。未确认使用者停止时保留依赖和 leader 锁；多个安全清理失败汇总报告。

### SDK 单次装配与认证

```python
runtime = assemble_runtime(config=config)
try:
    security = runtime.authenticate(Credentials(api_key=token))
    result = runtime.api.list(target_scope, security=security)
finally:
    runtime.close()
```

`authenticate(credentials: Credentials) -> RequestSecurityContext` 使用同次装配的认证器，
返回 `Surface.SDK` 上下文，业务方法仍显式传 security。缺安全配置、已关闭分别抛
ValidationError，认证失败抛 AuthenticationError，并发预算耗尽抛 RateLimitedError。
HTTP/MCP 的 peer、限流和协议解析仍由各入口负责。独立安全构建 helper 每次创建独立
上下文，不与已经装配的 SDK 隐式共享；共用 Runtime 须由公开 Server 装配入口显式注入。

`revoke(grant: Grant, *, security)` 是按 ID 撤销的兼容入口。其余字段不参与定位、
归属或鉴权；客户端应保留 `grant(...)` 返回对象，或使用
`Grant.for_revocation(grant_id)`。旧的无 ID 条件撤销应迁移为保存服务端 ID；缺失 ID
继续拒绝，不恢复条件匹配。归属从服务端真源读取，并原子绑定检查后撤销。

### 公开 Server 装配入口

`assemble_server_runtime(policies=None, config=None, *, security_runtime=AUTO_SECURITY_RUNTIME,
log_kv_backend=False) -> ServerRuntime` 从同一公开 API 包导出。Access 只传普通配置 mapping，
不解析内核私有成员。启用 `log_kv_backend` 且 INFO 日志可用时，记录装配后生效的 KV
后端和可用的本地路径。查询诊断信息失败时，只记录异常类型并继续返回运行时。
`MemoryRuntime` 提供 `api`、`authenticate(credentials)`、`start()`、异步
`start_background()` 和 `close(*, wait=True)`。异步宿主绑定其持续运行的事件循环；同步
宿主显式启动自有 loop，两者不暴露 Store 或任务控制器。默认无 watcher 时启动为 no-op，
关闭后不得重启；启动故障必须传回调用方。`ServerRuntime` 在该协议上增量提供只读
`security_runtime` 与 `audit`，转发同一启动/关闭路径。`assemble` 和 `assemble_runtime`
继续兼容原有调用方式。`MemoryAPI` 遵守冻结的接口契约。自定义 Runtime 需实现公开认证与
生命周期协议，并适配下述周期注册端口。

装配器在返回前完成 PDP 同源校验、显式 PDP 回绑、部署管理能力/空间路由约束复核和
认证器实际凭据真源的 Registry 替换。默认哨兵选择配置 Runtime；显式 `None` 不选择
入口认证，不隐式创建 DEV。显式安全组合若提供 PDP/认证器，必须按对应公开契约完成
绑定。历史部分组合只适配已有入口能力，不替代完整生产 SecurityRuntime 契约。
`audit` 与 API 业务审计同源；未装配为 None。句柄不暴露 raw Store、任务控制器等端口。

成功返回的句柄统一管理内核和已选择安全组合的生命周期；共享资源按现有所有者协议
去重关闭。绑定失败（包括取消）清理本次内核、保留主错误，不接管调用方注入对象。
Access 只调用公开句柄的 close，不承担二次绑定或检查 API 实现私有字段。

## 实现注册机制

```
jiuwen_memory/api/memory_api_impl/
    __init__.py             # 重导出实现类
    local_memory_api.py     # LocalMemoryAPI：PEP + 委托
    assembly.py             # assemble / assemble_runtime / assemble_server_runtime / _build_kernel
```

## 与其它 spec 的关系

| 关联 spec | 关系 |
|-----------|------|
| S01-ingest_access | add 路径中 Engine 内部调用 Ingestor |
| S03-control | 数据面委托 MemoryEngine，治理/授权/调度/space 面委托对应算子 |
| S04-retrieval | search 路径中 Engine 委托 Retriever |
| S05-construction | 目标 `HierarchyComposeOptions` / `EvolveMode.HIERARCHY` 的字段契约 |
| S08-config | 六类动态配置经 ConfigSource；不经本层业务入参写入 |
| F07-collective-memory | 本层是空间治理的鉴权点：入口到轴与动作的映射、空间事实一次读取、检索两族谓词的生成与注入均落在本层。多空间读写编排按「是否读 `security`」拆开——判权与谓词生成留本层，写入候选集的计算与跨空间的召回扇出落控制层 `control/collective/` |
| architecture.md §6 | 已实现 MemoryAPI 清单 |


### Runtime 自动建树注册

```python
async def start_background_jobs(
    scope: Scope, *, security: RequestSecurityContext,
) -> BackgroundJobStartResult: ...
```

这是 `MemoryRuntime` / `ServerRuntime` 的宿主启动接口，不增加 MemoryAPI、HTTP、CLI 或 MCP
方法，具体 API 对象也不暴露同名公开方法。Runtime 经装配期绑定的内部回调完成 PEP 和提交。
`scope` 是树驻留范围（`HierarchyComposeOptions.tree_home_scope`，简称 home）：
org/space 精确匹配，非空 user/agent/session 限定输入范围，空维度允许覆盖其子范围。
新父驻留完整 home，叶保留原 Scope；同一个 home 可包含多棵树，不是树 ID 或文件目录。
不会自动发现 home 或扩大到其他主体。注册前校验可信上下文、home 的
WRITE/UPDATE 权限和空间可写状态；当前不支持按 metadata 路由的逐候选授权。每次执行还通过
API 注入的 `BackgroundJobAdmission(scope) -> None` 准入回调复验原注册上下文的可信来源、
到期、在线凭据状态、当前 WRITE/UPDATE 授权和空间状态；刷新空间事实，不能沿用注册时
的许可。回调绑定 home，只允许该范围内目标，异常或读取失败按拒绝处理。
控制层仅持有并调用准入契约，不接收 security/actor、不自行判权。

`BackgroundJobStartResult` 包含 `job_ids: list[str]`、`skipped: bool`、`reason: str`。
树总开关或自动开关关闭/缺失时返回 skipped、空 job_ids 和 `hierarchy_disabled`；未绑定
TIME profile 时 reason 为 `hierarchy_profile_missing`。开启却未配置周期 Scheduler，或
缺少运行依赖、调度配置非法时明确报错，不降级为一次性任务。

```python
runtime = assemble_runtime(config=config)  # 配置示例见 examples/config_template.yml
# 当前身份有权访问的范围；空 session 表示涵盖这个 user/agent 下的各个 session。
home = Scope(org="org1", space="space1", user="user1", agent="agent1", session="")
result = await runtime.start_background_jobs(home, security=security)
if not result.skipped:
    info = runtime.api.job_status(result.job_ids[0], security=security)
    # 停止此 home 的任务：runtime.api.job_cancel(result.job_ids[0], security=security)
```

注册只等待任务登记，不等待首次构建；首轮在调度间隔到达后执行。同一 Runtime、同一
完整 home 的活跃注册复用定时任务 ID；取消后重新注册创建新任务，故障保护状态仍共享。
AsyncTimerScheduler 自有循环独立于调用方循环，允许用 `asyncio.run` 完成注册；宿主进程
须持续运行。结束时调用 `runtime.close()`，停止周期及排队任务并等待在飞构建收尾。
关闭后拒绝再次注册；watchdog 的 `start` / `start_background` 生命周期不变。

父定时任务状态不等于某轮执行结果：通过 detail 的 `last_run_id`、`last_run_status`、
`last_run_detail`（JSON 字符串）查看最近一次结果，也可用 last_run_id 查询该轮任务。
诊断计数、跳过语义与故障保护见 S03；注册仅存于本进程，重启后由宿主重新注册。


## search 的检索 pipeline 选择扩展键

`context.extensions["retrieval_pipeline"]` 接受非空字符串或 None；名称精确匹配，不做 trim
或大小写转换。缺省/None 保留原 profile/default 路由。API 复制参数袋后消费此键，转换为
`RetrievalQuery.pipeline`，不修改调用方 Context，也不继续透传给 ParsedQuery 或自定义召回插件。
SDK、HTTP、MCP、CLI 通过已有 extensions 通道传入，无需新增 search 参数。

请求上下文可信校验之后、单空间/跨空间分流之前，经 query application port 调用 Engine 的
公共校验方法；未知名称抛 ValidationError，附公开可选名单。即使跨空间目标为空也必须拒绝
未知名称，不把调用参数错误转换成空间 ChannelError。API 不访问 Engine 或 Retriever 私有配置。
选择只影响检索算法，不替代 scope/授权谓词校验；优先级与装配约束见 S03/S04。

## 角色关系记忆入口

> **状态：已实现（2026-11-05 设计修订）**。`role_*` 已并入 `add`/`batch_add`/`search` 并改名为 `continuity_*`、`quarantine_source`、`release_source`；`role_record`、`role_view`、`role_publish`、`role_mark_source_cutover` 已删除。剩余差距见 [F11 12.2](../features/construction/F11-role-memory.md#122-实现差距)。

本节各 DTO 的字段级定义、内部回执与关系头结构见 [S11 数据结构](S11-cross-agent-continuity.md#数据结构)，含义与用法见 [F11 第 5 节](../features/construction/F11-role-memory.md#5-数据结构)。

接续能力不再设独立的写入与视图方法：

| 能力 | 入口 |
|---|---|
| 可靠写入、历史导入 | `add(..., continuity=ContinuityWrite)`；`batch_add` 的 `BatchWriteItem.continuity` |
| 任务背景 / 职责视图 | `search(..., duty=, task_id=, anchor=, view_budget=)` |
| 任务登记与绑定 | `continuity_task(scope, request: TaskRequest, *, security) -> dict` |
| 可选进程内任务只读能力 | `continuity_list_tasks(scope, *, security) -> tuple[TaskSummary, ...]`；`continuity_read_task(scope, task_id, *, security) -> TaskSummary`；`continuity_read_task_records(scope, task_id, *, security, record_key=None) -> TaskMemorySnapshot` |
| 关系登记、复核、撤回（角色模式） | `continuity_relation(scope, relation: RelationRecord, expected_revision: int, *, security) -> dict` |
| 未知写入核对与投影修复 | `continuity_recover(scope, recovery: ContinuityRecovery, *, security) -> dict` |
| 来源隔离与解除（治理面） | `quarantine_source(scope, source_key, reason, *, security) -> dict`；`release_source(scope, source_key, *, security) -> bool` |

HTTP `/v1/<verb>` 与 CLI 由 MemoryAPI 契约反射；MCP 由 `memory_add` / `memory_search` 携带接续参数，另注册 `memory_continuity_task`、`memory_continuity_recover` 与（角色模式）`memory_continuity_relation`（沿用 `memory_<方法名>`；JiuwenSwarm 适配器为 `agent_memory_*`）；`quarantine_source` / `release_source` 通过 SDK、HTTP 和 CLI 提供，继续由 MemoryAPI 校验 `MANAGE_SPACE` 权限；内核 MCP 不注册这两个工具。不再提供跨空间发布（以现有 `grant` ＋ `continuity_task(attach)` 挂引用代替）与双写切换。可选进程内任务目录与记录投影不参与 HTTP/CLI 反射，也不是 MCP 工具。

仅显式配置 `continuity`（且 `mode` 为 `continuity` 或 `role`）才启用；未启用时带接续参数的 `add`/`batch_add`/`search` 与上述专用入口返回 `UnsupportedCapabilityError`。接续模式下 `continuity_relation`、`continuity_recover(kind=relation)` 返回 `UnsupportedCapabilityError`，`search` 带非 general duty 时降级（见下）。scope 必须是 org+space 的项目空间。API 执行项目权限、参与者元数据守卫及关系修订 UPDATE 权校验；任务 owner、绑定归属、回执归属与绑定状态由 Continuity 在提交时按同一任务记录判定，connector 配置校验经 `connector_policy` 策略回调注入。引用按真实 Scope 点读，不因 duty、任务绑定或图路径扩权。关系真源存于 Registry KV，不出现在普通 get/list/search 结果中。

### 共同参数、返回状态与传输

| 参数 | 含义与限制 |
|---|---|
| `scope: Scope` | Registry/事件/关系所属项目，必须给出 `org`、`space`，`user/agent/session` 为空；不是调用者身份 |
| `security: RequestSecurityContext` | SDK 必填 keyword-only 可信上下文；HTTP/MCP 由认证边界注入，不放入业务 JSON。同步 SDK 方法须在无运行事件循环的线程调用 |
| `MemoryRef` | `scope` 是原记忆完整五维 Scope，`unit_id` 是实际 MemoryUnit ID，`content_digest` 是 64 位小写 SHA-256；从已保存单元取得，不用消息 ID/任意摘要代替。摘要算法见 S11 |

专用入口中 `release_source` 返回布尔值，其余返回 `dict`。`committed` 表示该操作所要求的真源/回执已保存，不表示任务完成；关系写入还要求投影完成。`partial` 表示已有可恢复进度；`unknown` 表示写入确认不足，不能换新 ID 再写。可选关联发现的 `association_status` 与事件的 `status` 分开。

共通异常：`ValidationError` 为字段/模型/项目形状错误；`PermissionDeniedError` 为认证授权或依赖不可读；`NotFoundError` 为控制记录不存在；`ConflictError` 为修订过期、幂等键冲突、引用变化等；`WriteIncompleteError`（409）为可靠写入停在 unknown/partial；`UnsupportedCapabilityError` 为未装配接续能力或当前档位不支持。实际存储故障也可能抛出，不能把异常视为未写入证明。HTTP 状态映射沿用本规约「HTTP / CLI 与协议适配契约」。

### add / batch_add 的 continuity 参数（可靠写入）

`add(content, scope, source, *, security, ..., event_time=None, continuity: ContinuityWrite | None = None) -> list[MemoryUnit]`；`batch_add` 逐项 `BatchWriteItem.continuity`。

| ContinuityWrite 字段 | 默认值 | 含义 |
|---|---|---|
| `task_id` / `binding_id` / `event_id` | 必填 | 全局任务、有效绑定、产品侧稳定事件 ID；幂等键 = 连接、绑定、事件 ID 的摘要（`operation_id`） |
| `kind` | `"unclassified"` | observation / statement / judgment / result / experience / correction / unclassified |
| `classification_confidence` | `"unknown"` | low / high / unknown；low 强制降级为 unclassified，high 不等于事实确认 |
| `evidence_refs` | `[]` | 支撑事件的原记忆引用；写入及重试时核验 |
| `claimed_author` | `None` | 原文声称作者，不覆盖服务端认证归属 |
| `context_id` | `None` | 产品会话或上下文 ID |
| `source_locator` | `None` | 原文定位信息，写入 `MemoryUnit.source_ref` |
| `schema_version` | `"continuity-write/1"` | 固定版本；未知版本拒绝 |

参数映射：正文用 `content`；原事件时间用 `event_time`（t_event），`occurred_at` 仍是消息时间；职责背景用 `tags`（`duty:<id>`）；其余字段由内部写路径写入 `continuity_*` 系统元数据，公开调用方不得直接设置该前缀。

返回：committed 时返回正文单元；同键同内容重放返回已保存单元，不重复写正文；同键异内容 `ConflictError`；回执停在 unknown / partial 时抛 `WriteIncompleteError`，携带 `operation_id`、`status`、`refs`、`retry_action`（partial → `retry_original_write`；unknown → `recover_then_retry`，先调 `continuity_recover` 再重试）。服务端核对绑定连接与当前认证主体相同；`claimed_author` 不能替代此检查。

`batch_add`：批级与逐项 scope 须为同一项目空间，不同任务可同批；`idempotency_key` 与 `continuity` 同时给出时须一致。处理分五阶段（批量 unknown 回执 → 批量写正文 → 批量转 partial → 每任务一次背景追加 → 批量转 committed），派生与关系发现排入后续阶段。逐项结果在 `BatchWriteOutcome.operation_id` / `continuity_status` 上表达，不抛 `WriteIncompleteError`；单项失败按 `continue_on_error` 归集，被拒绝的接续项给 `continuity_status="rejected"`；`operation_id` 在写入路径回填（回执带下来的事件键）；鉴权拒绝及连接校验之前的失败不回填——事件键要先查绑定，有键/无键的差异会泄露绑定是否存在；连接校验通过后的失败（幂等键不一致、冲突系统键等）带回事件键；`continue_on_error=False` 时其后未执行的项留空串，以 `error_type="Skipped"` 标识。

### search 的接续参数（职责检索）

`search(query, context, *, security, ..., duty: str | list[str] | None = None, task_id: str | None = None, anchor: MemoryRef | None = None, view_budget: ViewBudget | None = None) -> RetrievalResult`。

| 参数 | 默认值 | 含义 |
|---|---|---|
| `duty` | `None` | general / diagnosis / testing / execution 或已配置职责名，或 1–4 个的列表；选择边类型、方向、优先级，不授予权限；视图路径下缺省解析为 general |
| `task_id` | `None` | 读取任务登记的共同背景作为起点，不要求交接确认 |
| `anchor` | `None` | 已知 MemoryRef 起点，优先于语义候选 |
| `view_budget` | ViewBudget 默认值 | max_depth=2、max_nodes=30、max_edges=60、max_paths=60、timeout_ms=1000；正整数，上限依次为 4/200/500/500/10000，服务端职责策略可进一步收紧 |

`duty`、`task_id`、`anchor` 均缺省时与改动前完全一致。任一给出时：`query`、`anchor`、`task_id` 至少一项非空（仅给 task_id 或 anchor 时 `query` 可为空串）；`context.extensions` 带 `spaces` 键时返回 `ValidationError`（首版不支持跨空间职责视图）；结果按 background → anchor → relation → semantic_candidate 排序，`top_k` 截断时追加非阻断 `budget_exhausted` gap；`RetrievalResult.paths` / `gaps` / `view_meta` 与 `RetrievedItem.view` 填充，schema 见 S11 `role-view/2`。权限不足的起点或路径以不泄露源身份的缺口表达；项目级权限不足直接拒绝。接续模式下不展开关系：返回普通任务背景与语义结果，`gaps` 追加非阻断 `relation_expansion_disabled`，`view_meta.mode="continuity"`。

### continuity_task：登记、查询和关联任务

签名：`continuity_task(scope, request: TaskRequest, *, security) -> dict`。

| TaskRequest 字段 | 默认值 | 含义 |
|---|---|---|
| `operation` | 必填 | create / get / find / bind / unbind / attach / close |
| `request_id` | `""` | 变更必填稳定幂等键，同键重试必须保持请求内容；get/find 无需填写 |
| `task_id` | `""` | create 由服务端生成，其他定点操作使用返回的全局任务 ID；find 通过本地上下文查找 |
| `expected_revision` | `0` | create 使用 0；其他变更使用最近读取的任务 revision。查询忽略此值 |
| `connector_id` / `context_id` | `""` | bind/find 使用：可信连接配置标识和该产品的本地上下文标识；不根据标题自动关联 |
| `context_source` | `"native"` | native 表示原生上下文 ID；adapter 表示桥接层生成的稳定标识 |
| `binding_id` | `""` | unbind 指定此前返回的绑定 ID；非创建者 close 必须携带自己在该任务上的有效绑定 ID |
| `background` | `[]` | 需要登记的 MemoryRef 列表；通常用于 attach，也可由 owner 随其他变更提交；非创建者 bind/unbind/close 不得携带；登记不复制正文、不授予读权限 |
| `required` | `true` | 本次 background 是否属于必需证据；不可读必需证据会影响接续就绪判断 |
| `reason` | `""` | 解绑原因，随撤销主体保存 |
| `title` / `description` | `""` | create 的任务检索文本；创建者 bind 仅补录历史记录空字段；非创建者 bind/unbind/close 不得携带 |
| `parent_task_id` | `null` | create 的直接父任务；Registry 计算 root_task_id，不由调用方传入 |
| `query` | `null` | find 先精确匹配 connector_id/context_id，无结果时再查询任务描述；只传 query 直接查询描述 |
| `top_k` | `5` | find 描述候选上限，1–100；精确结果不截断 |

变更返回 `{task_id, revision, replayed, task}`；`task` 含任务状态、绑定、title/description、parent_task_id/root_task_id 及可见 background。get 直接返回任务快照，包含 `background_partial`，不返回私有回执；find 返回 `{tasks: [...]}`，各项有 task_id/revision/title/description/state/match_type，语义项另含 score。connector_id/context_id 必须成对提供或省略；有精确结果时不回退语义检索，语义候选须用户确认后 bind。find 不证明调用者拥有任务中所有来源内容。控制记录独立保存在 Registry，不是 MemoryUnit。读取需要项目 READ，变更需要 WRITE；owner 管理任务元数据、背景和绑定。非创建者只能使用认证主体自己的启用 connector 自绑定，只能解绑自己的绑定，并须凭自己在任务上的有效 `binding_id` 关闭任务；非创建者 bind/unbind/close 不得夹带元数据或 background 修改。绑定归属、回执归属与绑定状态在提交时按同一任务记录判定；非创建者的新 close 还要求 connector 当前启用并覆盖项目，对未知、他人或已失效绑定的新请求先于修订检查统一返回 `PermissionDeniedError`。同请求已成功提交后，即使 connector 停用、任务关闭或绑定撤销，相同 `request_id` 和相同内容仍返回 `replayed=true`；同一 `request_id` 携带不同内容返回 `ConflictError`，回执状态在建立 connector/绑定归属后才向参与者披露。参与者回执在同一原子提交内记录服务端提交主体与确认的 connector 标识，不进入响应；缺少归属信息的存量回执不能作为参与者重放依据。创建子任务还需父任务所在项目 READ。失活绑定/关闭任务不能继续写入事件；修订冲突后先 get，再决定是否以新请求提交。

描述候选默认使用 Embedder，返回 `match_type=description_semantic` 和余弦 score。
`continuity.default.params.embedder: null` 时改用 BM25，返回
`match_type=description_bm25` 和正数 BM25 score；两种分数不能直接比较。
两种方式均只返回开放任务，保留精确 binding 优先及用户确认后绑定的流程；
已配置的 Embedder 故障仍报错，不回退。分词器及装配说明见 S11。

### continuity_relation：登记、复核或撤回关系

签名：`continuity_relation(scope, relation: RelationRecord, expected_revision: int, *, security) -> dict`。角色模式；接续模式返回 `UnsupportedCapabilityError`。

| 参数/字段 | 默认值 | 含义 |
|---|---|---|
| `expected_revision` | 方法必填 | 首次 0；更新填写当前关系修订。要求 `relation.revision = expected_revision + 1` |
| `relation_id` | 必填 | 稳定逻辑 ID，不使用保留前缀 `continuity:`；同修订重试内容必须一致 |
| `source` / `target` | 必填 | 两端 MemoryRef；方向按关系语义定义，不随查询方向变化；不允许自环 |
| `relation_type` | 必填 | 内置六类或启动配置注册的类型；定义见 S11。修订不改变既有端点和类型 |
| `revision` | `1` | 本次新修订，不是任务 revision |
| `status` | `"candidate"` | candidate / confirmed / needs_review / revoked；旧 proposed/retracted 兼容读取 |
| `evidence_refs` / `conditions` | `[]` | 可核查依据及适用条件；confirmed 必须有依据，verifies 必须有条件。确认关系不自动确认端点事实 |
| `schema_version` / `model_version` | `memory-relation/1` / `memory-relations/1` | 当前受支持的结构及关系模型版本 |
| `batch_id` | `""` | 选择性补建批次，供撤回核对，不改变权限 |
| `conflict_kind` | `""` | factual / temporal / advisory，空表示未分类 |
| `resolution` | `""` | prefer_a（source）/ prefer_b（target）/ both_valid / escalate / defer；仅 contradicts 可填写，advisory 不允许选胜者 |
| `resolution_reason` | `""` | 提交裁决时必填的依据说明 |
| `resolution_origin` / `resolution_refs` | `""` / `[]` | 裁决来源及验证关系依赖；显式人工裁决由服务端标为 human，自动策略填写其来源。不能靠自述来源获得信任 |

返回 `{status, relation_id, revision}`，`status` 为 projecting / committed。关系真源写入 Registry KV（先不可变修订记录，再原子替换关系头），不生成 MemoryUnit。首次需项目 WRITE；修改与撤回走**双条件**：①内容侧——对两端记忆都有 UPDATE 权；②登记侧——当前认证主体对应的连接须等于关系头记录的 `connector`，或调用者在项目上有 `MANAGE_SPACE`。旧关系头 `connector` 为空时只允许 `MANAGE_SPACE`。旧修订仅可为复核/撤回进行受控读取，不因此披露失效依赖。同修订同内容重试只补投影；projecting 可用 `continuity_recover(kind=relation)` 补投影。撤回写新修订，历史与正文保留。

### continuity_recover：核对未知写入与修复投影

签名：`continuity_recover(scope, recovery: ContinuityRecovery, *, security) -> dict`。

| 字段 | 默认值 | 含义 |
|---|---|---|
| `recovery.kind` | 必填 | event / relation / derivation；relation 角色模式 |
| `recovery.operation_id` | 必填 | event、derivation 使用写入回执的 operation_id；relation 使用 relation_id |
| `recovery.refs` | event 必填非空 | 已实际提交、可核对的 MemoryRef，必须位于当前项目 Scope；relation、derivation 可为空 |

事件恢复返回 `{status, refs, next_action: "retry_original_write"}`，恢复本身不完成背景关联；关系恢复从 KV 关系头核对 `payload_digest` 并补投影，返回 `{status, relation_id, revision}`；派生恢复只核对计划与输出标识。均需项目 WRITE；事件恢复逐条要求 UPDATE 并校验原连接主体。引用/内容与原回执不匹配时报 ConflictError，无可靠引用不能调用此方法猜测成功。MemoryAPI 不提供公开的全量索引重建入口，本方法不重新抽取正文、不做全量记忆迁移。

### quarantine_source / release_source：来源隔离与解除

签名：`quarantine_source(scope, source_key, reason, *, security) -> dict`；`release_source(scope, source_key, *, security) -> bool`。

| 参数/字段 | 默认值 | 含义 |
|---|---|---|
| `source_key` | 必填 | 隔离的来源连接标识，使用既有连接名 |
| `reason` | 必填非空 | 隔离原因，随记录持久化并写入入口审计 detail |

两方法归入治理面，按项目空间 `MANAGE_SPACE` 判权并落入口审计；隔离记录持久化于 Registry `/continuity/sources/{source_key}`，含 `reason`、`operator`（主体指纹）与 `quarantined_at`，释放即删除。隔离后：search（含视图）过滤该来源条目与其提交的关系；list 以系统过滤谓词下推、分页与 count 一致；get 单条返回 `PermissionDeniedError`。隔离只影响该来源，不改写正文、不删除关系；`release_source` 对未隔离来源返回 `False`。

### 显式事件时间与接续字段保留

`add` / `add_async` 新增可选 `event_time: datetime | None`，必须含有效时区，否则抛 ValidationError；映射 temporal.t_event，独立于 occurred_at（t_message）。显式时间是调用方提供的业务声明，不证明来源或事件真实性。`batch_add` / `batch_add_async` 接收批级 `event_time`，`BatchWriteItem.event_time` 逐项覆盖；`submit_ingest` 接收 `event_time` 并在入队前校验。三者的 `occurred_at` 仍只写消息时间，不能替代事件时间。派生输出不继承来源事件时间（见 construction/F11 §4.2）。MCP 的 add、add_async、batch_add、batch_add_async、submit_ingest 都透传该字段；legacy 文本 add、视频异步提交和 batch_add（`defaults.event_time` 与单项 `event_time`）同样支持。

公开 add/add_async、batch_add/batch_add_async（公共参数与每项合并后）、update 的 system_metadata 拒绝整个 continuity_* 前缀（含未来扩展键），统一返回 ValidationError；批量逐项失败沿用 BatchWriteOutcome.error_type。user_metadata 同名键只是用户数据，不具有接续语义。仅通过 `continuity` 参数经已鉴权的内部写路径生成系统接续字段，内部路径仍执行信任上下文校验、WRITE、空间可写、作者归属与审计，不向外暴露绕过标志。

## 可逆脱敏与用户访问边界

开启保护后，普通 add/batch_add/get/list/search/update 仍使用原方法签名，对 `redact` 片段
返回脱敏表示。路由预览、检索文本/query_context 及批量输入回显遵守同一策略；更新准备
与其他可信构建处理可使用本次原文，最终 MemoryUnit 在持久化及索引生成前保护。
受保护片段的原文不进入普通召回、后处理或响应缓存。`privacy_level`、`privacy_revision`、
`privacy_message_revision`、`privacy_rule_ids`、`privacy_categories` 是内核保留
system_metadata 键，调用方不能赋值；后两项仅为有限判级依据，不构成授权证明。

MemoryAPI 提供两个可选用户访问控制入口，不加入普通机器方法目录：

| 方法 | 契约 |
|---|---|
| `begin_human_view(payload, browser, *, security=None, primary_auth=None)` | 认证、READ 判权并暂存脱敏快照，返回人机挑战；登记使用受控邀请 |
| `finish_human_view(payload, browser, *, peer="")` | 验证一次性人机证明、复核资源，经 Engine 还原并返回专用终端响应 |

`primary_auth` 是可信宿主注入的延迟认证上下文工厂，不是 JSON 字段；API 内部进入它，
保留宿主常规认证的限流、审计和生命周期。进程内调用也可提供既有可信 `security`，
二者不可同时传入。未装配能力默认拒绝；采用非抽象可选方法保持已有实现兼容。
增量 `HumanViewRuntime.human_view` 只作转发适配，begin/finish 均调用上述 API 方法。
HTTP 提供
`GET /security/privacy`、同源静态脚本及 `POST /security/privacy/begin|finish`；
访问 begin 在 API 内执行常规认证，经 get PEP 和 Engine 查询脱敏快照，交由
PrivacyProtection 短期暂存；认证挑战绑定服务端实际 Scope/ID/revision、请求身份和浏览器。
finish 在 API 内委派人的证明验证，仍调用正常 get PEP 检查当前权限和快照；仅 ACTIVE
且版本有效时，由 API 经 Engine 的独立 HumanViewRenderer 能力组装首次快照，结果经
API 返回终端。普通 HTTP `/v1`、CLI 与 MCP 机器工具不注册这些用户访问控制入口。
不提供 reveal 布尔参数、可复用解密 bearer token、明文结果轮询或 SDK/MCP 还原工具。
该能力关闭/未装配不改变普通接口。`allow` 的直接写入豁免不属于仅人可见保证；
逐项请求/响应、挑战消费、审计及故障语义见
[S10 用户访问控制契约](S10-security.md#隐私保护与用户访问控制)，配置见 S08。

## 逻辑分片查询扩展（已实现）

关联 [F09](../features/storage/F09-logical-sharding.md) 和 [S06](S06-storage.md)。search/list 的 extensions.shards 缺省为全部逻辑分片；显式值须为非空合法字符串集合，null、空集合及未知名称报 ValidationError。启用通道不支持该能力时明确报不支持，不返回未经约束的数据。

**当前实现状态**：KV / 向量 / 全文 / 实体 / 关联图通道与 list 已落地；图支持 shared / split，
证据图不分片。图召回器声明分片支持，请求带 `shards` 时在截断前按节点标签过滤；
返回前由数据面按生效归属做一次批量校验，被排除的候选不进入结果。

分片归属在创建时确定，可由部署配置从调用方允许写入的 metadata 字段取值。`update` 默认 `SUPERSEDE` 生成新版本，新版本按修改后的内容落位；`mode=OVERWRITE` 原地覆盖不搬迁，部署开启 `relocate_on_update` 时由存储层在后台搬迁，搬迁期间该记忆的 update / delete 返回可重试的 409。单源派生继承显式输入，多源合并和摘要按自身创建内容路由。shards 约束返回记录的归属，不保证内容来源隔离，也不替代授权；过滤始终与真实 Scope/权限取 AND。层级及 Schema 属性扩展同样受约束。按 id 普通 get/update/delete 不依赖 shards。

共享与拆分索引不改变该外部语义；图拆分会丢失跨分片多跳，全文跨索引排序可能近似。派生状态陈旧可导致欠召回或排序偏差，返回内容须来自当前真源。归属/必需后端故障明确失败，图 Scope 变更未完成返回可重试错误。请求前置校验不代表业务逻辑已在当前版本实现。

## AutoSwarm Agent 能力样本

AutoSwarm HTTP adapter 在画像召回和写入中复用 `search` 和 `add`。Desk 现有 Python 宿主通过认证 HTTP 接收操作，固定主会话、安装和项目后使用同一 HttpServer 的内核完成读写。CLI 和宿主均验证主 Agent 的运行授权；宿主再次验证任务回执、派工关系及工作区，生产者和结果字段从真实回执生成。

画像 `add` 使用空 `content`，`system_metadata` 包含 `memory_type=agent_capability`、`target_agent_id`、`source_app=autoswarm` 及单段 `sources`。来源段的 `id` 等于 `task_id`，`role=assistant`，`text` 承载任务摘要和验收证据。`user_metadata` 包含 `provider`、`outcome`（`completed` 或 `failed`）、`dimension`（`development`、`testing`、`data`、`research`、`office`、`multimodal 之一）、整数 `score`（1–5）、`task_id`、布尔值 `accepted`、正整数 `review_version` 和可选的 `model`。验收通过时分数为 3–5，拒收或失败时分数为 1–2。内核补齐 `agent_id`，写入 `tier=semantic`、`memory_class=long_term_memory` 的样本。幂等范围为安装作用域、验收者、目标 Agent、任务和版本。同版本不同内容返回冲突。

画像 `search` 使用同一可信上下文和 `user_metadata.dimension` 条件，在当前安装项目内查询 `agent_capability` 并跳过已修订样本。普通 Search 和 List 排除该类型。只有经过安装身份核验的 AutoSwarm Portal 会话可列举和读取本安装、当前项目的画像样本。通用本机 Operator 和 JiuwenSwarm 均无此权限。Portal 对每个任务只计入最高复核版本，按维度计算有效样本的算术平均值并四舍五入到一位小数；无带分数样本时显示 3.0 和“暂无样本”。旧样本仍可显示在历史详情中，但不计入均值。用户可按项目、Agent 和维度设置 1.0–5.0 的一位小数覆盖值；覆盖启用时作为显示分数，清除后恢复系统均值。覆盖值保存在记忆 home 的 `data/autoswarm-agent-profile-scores.json`，不改写画像样本。

## 群体文档入口

### 通用群体记忆

`add` 与 `add_async` 通过 `system_metadata["sources"]` 接收瞬态来源对象数组。每段含 `id`、`role`（`user`、`agent` 或 `assistant`）和 `text`。带来源的调用使用空 `content`。来源与 `coords` 在入口校验，自动抽取的原始来源正文不直接存入条目。签名及 HTTP 顶层字段沿用原接口。

默认群体来源仍使用 `infer=True` 抽取。显式日记允许 `system_metadata={"infer": false, "record_kind": "daily", "sources": [...]}`，仅接受一段不带 selection 的来源，role 仍为 user/agent/assistant。该路径不调用抽取模型，按来源观察日期为原文加 `[YYYY-MM-DD]` 锚点；无发生时间时取部署本地日期，锚点与日记文件日期落在同一日历日，不将计划改写为完成，不推测事件日期；显式 event_time 仍独立透传。必须具备宿主绑定项目及全部绑定维度的当前成员权；落点固定 project/daily_memory、不可分享，仍复用作者标记、去重和文档/索引写入。

企业版 Work 另支持 `record_kind=personal_daily`。宿主主成员须核对内容是用户本轮亲自提供的原文。网关从已验证的项目维度移除该用户的完整前缀，绑定普通项目。仅允许本人非委托、空 session 的 `main_agent`，同时要求项目和团队有效成员资格、单一 user 来源及 `infer=False`。复用上述日期、作者和去重规则，只写该用户普通项目的 `daily_memory`，由内核标记 `personal_daily=true`，不带群体维度或分享字段。Team 补查同一普通项目时只纳入有此标记的日记。

个人日程的正文格式为 `[YYYY-MM-DD] [个人日程] 原文`，便于在同一份日记中按完整正文区分同日同文的普通记录。正文标签不授予召回权限。仅凭 Markdown 重建索引时，不从正文推断 `personal_daily`。

`record_kind` 是瞬态控制字段，不写入条目。拒绝其他取值、与 `infer=True` 混用以及调用方自行注入 `memory_class` 或 `personal_daily`。

返回仍为实际写入的 MemoryUnit 数组；空数组可以表示无候选或全部去重，不等于异常。Swarm 适配工具 team_memory_write 返回 success、written（实际返回条目数）与 status（written/no_new_memory）；no_new_memory 不保证某条目标事实已经存在，也不能作为新增成功的证据。审计及日志分别记录 sources、accepted、written、deduplicated 和成员/落点跳过计数。

可信宿主为群体调用绑定项目、团队和 Group。写入可在 `system_metadata["coords"]` 请求子集，检索可用 `Context.extensions["coords"]` 收窄。显式跨空间检索继续使用 `extensions.spaces`，该键与群体调用互斥。

`read_md_file` 和 `edit_md_file` 可在可信群体请求中使用 `extensions.collective_target`。项目、团队和 Group 共享文档要求当前维度的有效成员权，`agent` 目标按当前智能体身份定位，画像按用户归属。项目可指定 `MEMORY.md` 或合法日历日期 `YYYY-MM-DD.md`，画像使用 `USER.md`，其余目标使用 `MEMORY.md`。Team 按日期读取群体项目日记时先按原文件取行范围，再按获准的来源坐标筛选。普通项目日记使用独立入口。编辑修订唯一可识别的正文块，保留原条目身份与权限相关元数据，审计记录实际编辑者。

`init_collective_dimension`、`add_collective_members`、`remove_collective_members`、`list_collective_members` 提供成员治理。MCP 以 `memory_<方法名>` 注册这四个工具，沿用 MemoryAPI 的授权规则，不接受调用方自行提交的 `security`。Swarm 专用管理身份可初始化全员为普通成员的名册。初始化幂等，显式添加可恢复成员权。移除保留贡献历史，同时撤销该维度的成员权限。

管理员显式传入 `dimension=None` 时可在当前组织内按稳定专家身份撤回团队与 Group 成员权，用于专家模板退役。该入口仍要求组织管理身份。

## Portal 通用标签更新与视频投影

HTTP 继续由 MemoryAPI 反射暴露同名方法，无新增路由。Portal 浏览器子集的单条 update 仅接受 `patch={content}`；视频标签编辑只使用 batch_update。
`batch_update` 浏览器请求必须包含 `selector={scope,unit_ids}`，1–200 个非空不重复 ID；
只可附加 patches、continue_on_error，禁止广域选择器和 limit。patches 为一个统一补丁或
与 IDs 对齐的逐条补丁，仅接受 tags 和显式 overwrite。tags 为最多 20 项字符串数组，
每项去空白后非空且最多 80 字，无控制字符或中英文逗号，去重，空数组表示清空。
全部目标须先经个人归属与 ACTIVE 复核，内核仍逐项鉴权；返回原 BatchUpdateResult.outcomes，
HTTP 200 不等同于每一项都成功。

视频资源详情/列表附加完整 scope、tags_editable，并继续返回关联有效 CLM/ELM memories。
提交过解析的资源 tags 是关联有效记忆 tags 的去重并集（空集合也为真源），资源初始 tags
只在尚未提交时展示；不向资源记录回写编辑副本。仅成功解析且存在有效记忆时可编辑。
文字匹配使用文件名及当前标签，先匹配、计数再分页；无文字筛选只读取当前页记忆。

## HTTP 视频图文归档模式

当 http.portal_video.storyboard_mode=true 时，原生 API 不变，资源详情增加
storyboard_mode、storyboard_state、original_state、temporary_until、can_rebuild_storyboard 和 slides。
slides 每项包含 memory_id、start/end、采样 time、index、受控 url，只返回关联有效 CLM。
同一 memory_id 可对应多项图片，默认每个 CLM 五张，极短区间及总计 200 张预算自适应减少；
客户端按 memory_id 分组，不得假定 slides 与 CLM 一一对应。卡片 sprite 使用独立密集采样时间表。
状态为 not_requested/running/ready/failed/source_expired；源状态 present/releasing/released。
资源 original 媒体接口在此模式返回 410；未开启模式的其他宿主保持原视频交付兼容。

新增 GET /v1/portal-videos/resources/{id}/media/frame/{version}-{index}，版本为 20 位十六进制、
索引为四位十进制且须命中完整清单；拒绝任意文件名、旧版本及未授权资源，响应 JPEG/no-store。
新增 POST /v1/portal-videos/resources/{id}/storyboard，空 JSON，仅显式授权用户可请求重建；
返回 202 表示维护待处理，不代表生成成功。原生未完成或无源且无归档返回明确冲突/到期错误。
图文模式下原有 poster/sprite 重试同样转入此维护链路，不启动并发原视频预览任务。

归档由内核在视频写入成功后启动，HTTP 与 SDK 共用归档处理。图片 GET 不触发生成；HTTP/SDK 授权资源列表可唤醒已提交归档待办，不重复摄入。HTTP 提交及重试自动调度归档，包含独立 HTTP 资源库。已有登记的原生成功资源可迁移。
清理前重读任务和权限并核对完整 CLM/图片/封面/雪碧图；原生成功归档失败不能走 TTL 删除。
未提交或原生失败且无在途任务的源副本可按期限释放。源释放后记忆、图片、标签及语义检索保留。

## 原生视频归档宿主能力

已配置本地视频准入的 LocalMemoryAPI 在 VIDEO 写入后接续资源归档，覆盖 add/add_async、batch_add 及复用 add 的 submit_ingest；无需调用方额外登记 Portal 资源。核心写入回执与归档状态独立，归档异常不将已提交记忆报告为未写入。

可选只读属性 `MemoryAPI.video_resources` 未装配时返回 None，装配时供受信宿主执行带显式 Scope、当前 security 与同一 API 的资源列表、详情、媒体读取和归档重试。该能力不是新增反射 HTTP 动词，浏览器不能自报身份、调用实现私有成员或提交任意本机路径。现有 Portal 资源传输路由继续兼容。直接调用内部 Engine 不属于公开接入契约。

该属性类型为 `VideoResourceService | None`。受信宿主可调用 `create_video_resources(settings, config=None)` 建立独立资源服务，并负责关闭；settings 只接受宿主配置。公共 API 导出服务协议、`VideoResourceError` 和稳定路由前缀，不导出归档、预览或数据库实现模块。

写入中断且提交结果未知时，资源必须保留已知记忆 ID 和需对账标记；禁止未经对账重新提交同资源，也不得自动清理其副本。原生图片不会自动为历史上没有资源登记的旧任务回填。

视频理解或 ASR 被宿主运行时停用时，视频能力查询的 missing 含 vision_disabled 或 asr_disabled，parse_enabled=false。
supports_video_ingest、prepare_video_ingest、原生受管准备和规约共同复核运行时开关；禁用不限制已有资源读取。
模型开关及弹窗保存协议见 S08，不增加 MemoryAPI 业务方法或改变既有摄入参数。

视频资源文字或分类筛选最多复核1000个候选资源，项目/来源过滤先于此上限；超过返回413并要求缩小范围，不返回截断计数。普通无文字/分类列表仍仅物化当前页。列表/详情遇到关联记忆缺失时忽略该项，卡片保留且可遗忘；媒体访问仍要求全部关联记忆存在且有效，不因缺失放行；权限拒绝和后端故障不按缺失吞掉。媒体流开始后异常关闭连接，不再追加错误响应。

`delete_md_file` 的跨行 old_text 选择器先按授权路径中实际 Markdown 块的完整正文子串匹配，再判断可见路径是否唯一；不同块中零散出现各行不算命中。存储写窗口再次按完整物理块校验；共享画像逐行索引不限制选择器必须在单个索引单元中。正文唯一时不因手工修改标题而拒绝，标题只用于重复正文消歧；工具仅传 item_id 同样有效。
