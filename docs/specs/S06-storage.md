# S06 — 存储层（Storage Layer）

## 元信息

| 项 | 值 |
|---|---|
| 关联模块 | jiuwen_memory/storage/ |
| 最近一次修订日期 | 2026-12-25 |
| 关联特性补充 | docs/features/api/F04-memory-metadata-separation.md |
| 关联特性文档 | docs/features/F01-system-spec-design.md，docs/features/api/F01-memory-api-impl-design.md，docs/features/construction/F07-memory-write-entry.md，docs/features/construction/F19-dedup-batch-vector-search-and-build.md，docs/features/control/F02-control-isolation-and-audit.md，docs/features/control/F05-cloud-engine-design.md，docs/features/retrieval/F03-metadata-filtering.md，docs/features/retrieval/F05-storage-retrieval-pipelines.md，docs/features/common/F03-scope-space-isolation.md，docs/features/common/F08-memory-tree.md，docs/features/common/F04-security-interfaces-and-encryption.md，docs/features/storage/F02-postgres-backend.md，docs/features/storage/F03-storage-ssl.md，docs/features/storage/F04-unified-storage-design.md，docs/features/storage/F06-composite-recaller-assembly.md，docs/features/storage/F07-storage-manager-domain-store-split.md，docs/features/storage/F08-document-memory.md，docs/features/storage/F10-es-entity-refresh-and-semantic-capability.md，docs/features/storage/F11-elasticsearch-7x-compat.md，docs/features/storage/F12-mysql-kv-backend.md，docs/features/storage/F14-mariadb-vector-backend.md，docs/features/storage/F15-mysql-fulltext-backend.md |
## Markdown 块更新契约

领域存储通过 `profile_unavailable_reason` 声明画像能力，空字符串表示可用。`profile_snapshot` 和 `publish_profile` 对目标用户分别执行 GET 和 UPDATE，迁移旧文件同样要求 UPDATE。`profile_input_window` 和 `profile_inputs` 按 GET 授权，读取正文还需逐来源范围授权。所有操作继承认证主体的 `StorageAccessContext`。
隐私文档模式支持整文档摘要和文档巩固。带有效保护修订的脱敏正文可用于生成摘要，
巩固合并仍排除带隐私分级的条目。摘要发布前按 Scope 批量复核输入，只有同范围且
版本与权限仍有效的来源才能向摘要传递可还原的片段引用。
影子索引通过 `supports_profile_inputs` 声明增量能力，提供 `profile_input_high_watermark`、`profile_input_owner_scopes` 和 `profile_input_page`。正文、生命周期、有效期或类别的修改产生新序号。SQLite 增量读取发现已跨过的生效或过期时间时也产生序号。画像正文仅保存在 Markdown 中。普通条目巩固按任务目标和来源 Scope 分别记录进度。个人文档任务升级本人选材权限时使用独立游标按批重扫，复用同一目标的持久簇。文档影子索引按任务目标保存持久簇成员，按当前批次的分区或簇读取，复核正文摘要、生命周期、有效期和授权 Scope。共享文档在分页截断前按文档路径过滤。SQLite 使用每目标的独占写锁协调条目巩固阶段，版本在短事实修改前及成员提交时复核。确认条目进度并释放锁后再生成文档。条目硬删除或换文档时剔除旧成员。提交保持条目 ID、Scope 和文档路径，先在文档写窗口内比较送判快照，待改写或移除的块可唯一定位时才写回。
画像增量读取和显式候选共用画像输入判定，排除 `system_metadata.is_credential` 标记为真的记忆。

非文档模式通过授权 Scope 扫描和版本标记提供有界巩固输入。成员和已读标记存于同一 KV 的独立命名空间。具备 `supports_atomic_batch` 的 KV 实现 `compare_and_swap_many`，对不同 Scope 下的完整键值逐一比较，全部匹配后才一起提交更新。空预期值表示键不存在或已过期。发生冲突时不得更改任何键。默认巩固以此原子提交两条 MemoryUnit 及索引修复记录，进度修改也检查原快照。索引投影更新成功后按原修复记录条件删除，失败时下轮先补齐。巩固分区从 clusters-v2 升级到 clusters-v3 时继续补齐对应目标的旧索引修复记录。内存 KV 的恢复限于进程存续期间。分片或其他端口没有同等提交保证时不得伪装为已支持。

巩固提交按完整 Scope 与 ID 校验前后两条记录的身份，在各自 Scope 内复核并写回。
`commit_consolidation` 的可选 `on_commit` 回调只在两条真源写入均成功时执行一次。
KV 路径在原子 CAS 写入两条记忆及修复记录后、刷新检索投影前执行该回调。调用方在此登记
已提交结果，存储稍后遇到刷新失败时仍会保留修复记录。
集体文档中的日期日记仅属于 Project。Team、Group 和 Agent 的集体文档入口只接受 MEMORY.md。

目录摘要的 Markdown 文件只保存正文。文档影子库按文档路径与正文摘要记录来源和授权范围。
发布复用巩固写锁，先写入新旧两版元数据，再原子替换正文，中断时旧正文仍能匹配原元数据。
可读取旧版内嵌注释及独立元数据，后者在成功刷新后清理。读服务仍复核来源。

`memory_summary.md` 是对应 `MEMORY.md` 的派生摘要，复用画像的整文件条件发布和原子替换。路径由已授权的源文件派生，摘要正文与其来源范围、候选摘要值及入选条目引用一并提交。发布前在文档写窗口内复核入选记忆和摘要版本。读取派生摘要时复核入选条目的当前正文、归属和授权。长期摘要对文档存储使用无筛选的 `DomainStore.list(require_complete=True)`，遇到无法解码的影子条目时终止生成，普通列表仍可跳过损坏记录。旧命名的摘要保留在磁盘上，默认任务会从当前记忆生成新文件供预读。两种命名的摘要文件都跳过影子索引和普通 Markdown 文件监听。

默认本地范围 `(org="__default__", space="", user="__default__")` 的 Dreaming 画像相对路径为 `memory/dreaming/user_profile.md`。其余范围使用 `memory/dreaming/<用户范围摘要>/user_profile.md`，摘要来自组织、空间与用户，不包含 agent 或 session。首次读取时可从同一范围的旧路径迁移，保留正文和游标。当前路径优先，其次是旧版 `memory/dreaming/<用户范围摘要>/user_profile.md`，最后是 `users/<用户范围摘要>/memory/dreaming/user_profile.md`。

`MarkdownStore.replace_content(scope, md_filename, old_content, new_content, *,
new_title=None, old_title=None) -> bool` 定位并替换首个符合条件的块。
`new_title=None` 保留原标题，空串清空标题，非空标题归一为单行。
`old_title` 非 None 时联合匹配标题与正文；标题漂移时仅在可替换块正文唯一时
退化匹配，重复正文不猜测目标。候选统计与实际替换共用首个换行拆分口径，
无换行的裸正文块不参与；未提供旧标题时按正文首个命中替换。
未命中返回 False，`remove_content` 仍按正文删除首个命中。

`edit_content` 要求 old_text 在文件全文中唯一，支持任意子串及跨块编辑。
USER.md/MEMORY.md 单行正文变化时，可同步替换未显式编辑标题中的唯一旧事实片段；
概括性标题、daily 团队标题及跨块编辑标题不自动改写。
文件编辑后标题同步到 shadow，重复正文结合块位置和旧标题定位，不仅按哈希覆盖；跨块编辑降级新建条目时若任一被替换旧块带 `is_credential`，新块必须保守继承 `is_credential="true"`。普通文档的看门狗处理手工编辑时须先读取被替换块的分类信息：1 对 1 替换保留原块 `is_credential` 与 scope，多块替换或无法查回旧块时保守标记 `is_credential="true"`，纯追加新块不误标。
标题与正文同次文件写入，shadow 更新失败时恢复文件快照并补偿索引。

## 显式明文维护增量能力

授权代理按 CAS 的预期值与新值选择存储动作。首次创建、覆写、删除与仅检查缺失分别要求 ADD、UPDATE、DELETE 和 GET。租约的剩余 TTL 查询使用目标 Scope 的 GET 权限。

KVStore 增量提供非抽象 `compare_exchange(scope, key, expected, replacement) -> bool`：
完整 Scope/key/value 原子匹配，保留原绝对到期时间；replacement=None 为比较删除。
缺失、过期、变化返回 false，不创建记录。无法提供原子性时明确报不支持，禁止读后
普通 update/delete 兜底。`migration_identity()` 返回仅供维护去重的物理位置身份，
不能输出连接秘密。既有 ABC 抽象方法集合不变。
加密 KV 对调用方比较明文，再对底层原始密文执行原子条件更新或删除。
SQLite 的 insert 在数据库写事务中判断缺失并以唯一主键插入，不能用 REPLACE 覆盖竞争
写入；CAS 的有效期时钟在实例锁与 SQLite 写锁取得后采样，保留原绝对到期时间。

受保护端口的可选 PlaintextMigrationTarget（storage/migration.py）契约包括
migration_validate_scope/migration_identity/migration_scopes/migration_scan_supported/
migration_records(scope, *, after="", max_value_bytes=...)/
migration_key(unit_id)/migrate_plaintext(scope, key, expected, *, operation,
existing_only=False)。记录扫描仅在已判权 Scope 内，密文仍需认证；迁移通过公开 provider
加密，写前及持久化回读校验，现有记录以 CAS 保留 TTL。existing_only=true 禁止把扫描后
消失或到期的记录重新插入。显式文件导入可插入缺失目标；clear 不删除密文。
MigrationVerificationError.committed=true 标识提交后的回读失败，不自动回滚为明文。

有界扫描须显式声明支持；KV 默认拒绝，不允许以全量 scan 兼容。migration_records 返回
MigrationRecord(key, value, cursor) 迭代器，cursor 表示该条之后的位置；value=None 表示
超过单条读取上限，后端须在传回 Python 前拒绝物化大值，工具报 record_too_large。
KV 的可选 migration_read(scope,key,*,max_value_bytes) 同样在后端限值；None 表示超大，
缺失抛 NotFoundError。转换前比较及提交后校验均须使用有界读取，不能退回普通 get。
内存/SQLite/PG 按至多 64 个 key 分页并逐条有界读取；Redis 用 SCAN 游标及未处理 key
列表保留页内进度，Lua STRLEN/GET 在一次原子调用中限制返回体。Redis SCAN 可重复键，
已有转换须保持幂等；同一批预算耗尽时应返回续跑位置，不能丢掉未处理页内键。

位置和保护依赖来自实际 manager 清单与公开插件能力，未知枚举/CAS 能力须明确失败。
FS 资产、索引投影和治理记录不能按 MemoryUnit 猜测迁移；索引维持部署加密契约。
非信封输入的专用 PlaintextDataError 仍在底层终止读取，沿原 BackendError 异常契约传播；
存储不得返回原明文、错误对象冒充 bytes 或空内容。

## Metadata 物理存储契约

索引记录保留 `system_metadata.<key>` 和 `user_metadata.<key>` 的逻辑路径。Milvus 与
PostgreSQL JSONB 使用完整路径作 key；Elasticsearch 写入时展开为对象层级，使
`metadata.user_metadata.<key>` 等 DSL 路径可下推。Store record 自身的 `metadata` 名称不变。
## 范围 / 边界

**管什么**：
- 管理面 `StoreManager` 契约（能力发现、命名端口暴露、统一授权代理、健康聚合）与数据面 `DomainStore` 契约（MemoryUnit 领域 CRUD 与检索适配），分处 `store_manager.py` / `domain_store.py` 两个独立 ABC
- `CompositeStoreManager` / `CompositeDomainStore` 默认组合实现
- `StoreManagerProducer` 注册与 `store_manager` 配置命名空间（全局唯一 manager，经 `globals.store_manager` 指名）
- MemoryUnit 领域 add/update/delete/get/list
- StorageSecurity 数据面授权和 StoreSecurity 数据保护能力边界
- 可配置真源（文档/结构化）的 KV 存储抽象
- KV 加密装饰器（EncryptedKVStore）
- 多后端索引存储抽象：向量（VectorStore）、全文（FulltextStore）、图（GraphStore）、融合（FusionStore）、文件系统（FSStore）、实体反向（EntityStore）、markdown 视图（MarkdownStore）、文档影子索引（DocumentShadowIndex）
- 统一 CRUD 动词（insert / delete / update / get）
- 检索型存储的 search 查询
- scope 原生隔离（scope 为显式第一入参，物理约束在该 scope 内）

**不管什么**：
- 不管理 grant/revoke、授权策略生命周期或业务权限模型
- 不做检索编排（由 `jiuwen_memory/retrieval` 层负责）
- 不做索引构建逻辑（由 `jiuwen_memory/construction` 层负责）
- 不实现具体后端（实现在 `*_impl/` 下，通过 Producer 注册）
- 不解释或维护父子业务语义；通用 CRUD 不执行 hierarchy 级联

### 项目共享存储能力

`StoreCapability.PROJECT_SHARED_MEMORY` 表示文档存储能按空文档项目保存并读取项目共享
`Scope(org, space)` 的记录。MarkdownStore 必须支持共享空间写入、文档读取及按空 `project`
定位，ShadowIndex 必须支持相同范围、过滤和删除语义；两端各自声明能力，不能由一个端口的
能力推断另一个端口。实际装配还须开启文档写入，缺任一端或关系型替代实现时保持原私人
Scope 召回。权限检查、过滤、合并与能力查询的跨模块契约归 S02；本能力不改变 StoreManager
能力枚举、存储健康或写锁规则。

## 不变量

1. **scope 原生隔离**：`scope: Scope` 为每个 Store 方法的显式第一入参，不放进记录/查询结构体、也不编进 `metadata` / `filters`。
2. **记录 id 在 scope 内唯一**：`insert` 冲突 / `update` 缺失按 `(scope, id)` 判定；后端可用 `scope + id` 生成物理主键，保证同一逻辑 id 在不同 space 下互不冲突。
3. **统一 CRUD 动词**：insert（增）/ delete（删）/ update（改）/ get（查），各存储接口保持同一命名。
4. **检索型存储额外提供 search**：fulltext / vector / graph / fusion 在 CRUD 之上再提供 `search` 查询。
5. **vector/fulltext 的 recall 为可选能力**：`VectorStore.recall` / `FulltextStore.recall` 在 `search` 之上按需回带命中行 payload（`metadata`），基类默认抛 `NotImplementedError`，**不强制**每个后端实现；调用方（`VectorRecaller` / `KeywordRecaller`）仅捕获此异常回退 `search + get` 两段式，真实后端及授权错误原样传播。请求 metadata 时必须完整回带，不得仅投影 `unit_id` 等部分键。原 `search`/`get` 的输出与语义不变。
6. **kv 区分 list 与 scan**：`list` 是 `/memory/` MemoryUnit 的过滤、计数、排序和分页查询；`scan` 是无业务语义的 scope 内原始 key-value 扫描；`scopes` 枚举已有 scope。`mget` 是 `get` 的批量互补：一次召回多条、省逐条 `get` 的接口往返。返回与 `keys` 下标一一对应的 `list[bytes]`，**不去重、按位置返回**（调用方可传重复 key、各下标独立返回，语义同 Redis `MGET`）；缺失语义与 `get` 一致——任一 key 不存在即抛 `NotFoundError`，不静默省略（「索引↔真源短暂不一致」的兜底由调用方负责）。重复 key 的去重亦由调用方（如 `UnitReader.load`）负责，不下沉到本接口。
7. **fs 提供 stat**：stat（文件元信息查询）。
8. **scope 对 key/路径做命名空间隔离**：kv / fs 是通用原语，`scope` 入参用于对 key / 路径做命名空间隔离（同一逻辑 key 在不同 scope 下是相互隔离的不同物理键）。
9. **接口与实现严格分离**：顶层 `.py` 是纯抽象，不 import `*_impl/`。
10. **生产过滤先于截断**：生产检索后端必须完整编译所支持的 `FilterExpr`，并在
   `limit/top_k` 前执行；不允许依赖检索层后置过滤替代生产下推。
11. **metadata 原生类型入库**：Document / VectorRecord 的 metadata 保留 JSON 标量
    原生类型，不统一字符串化；不同类型之间不做隐式比较转换。
12. **metadata 过滤区分标量与数组**：`EQ` / `IN` 的正向匹配只命中标量，
    `CONTAINS` 只命中数组成员；`NE` / `NOT_IN` 是对应正向谓词的逻辑否定（含缺失字段命中；空 `IN` / `NOT_IN` 分别语义为恒假/恒真，不得因空数组触发后端语法错误）；范围算子
    只作用于标量，数组字段不按「任一成员命中」判定。后端若原生不保留单值/数组形态，
    必须用内部派生字段恢复语义。`system_metadata.is_credential` 在内存过滤、索引写入投影、文档影子索引下推及所有远端检索后端的查询目标编译中必须统一归一为 `"true"` 与 `None`/`NULL`（兼容布尔 `True` 与大小写/空白不敏感 `"true"`；`IN`/`NOT_IN` 含真值时归约为同构 `["true"]`）。具体后端实现见 `jiuwen_memory/storage/AGENTS.md`。
13. **所有 Store 必须实现 `store_type()` 和 `health()`**：继承自 `BaseStore`。
14. **多租户隔离默认依赖逻辑 scope 边界**：当前不要求物理分库/分 collection，但要求同一逻辑 key/id 在不同 scope 下严格命名空间隔离。
15. **EncryptedKVStore 只装饰 KV，不实现算法**：写前加密、读后解密通过注入的 `CryptographyProvider` 完成；`list` 在解密后执行 MemoryUnit 过滤，不能把过滤下推到密文 raw KV。
16. **space 是 scope 的硬分区维度**：`scope_segments(scope)` 使用 `org/space/user/agent/session` 五段；`scope_dims(scope)` 在 `org` 非空时即使 `space==""` 也下推 `space == ""`，避免空 space 查询跨到非空 space。取值到段必须单射：`%`、`/`、`:` 按 `%25`/`%2F`/`%3A` 可逆转义（`decode_scope_segment` 还原），空维度占 `_`，因此真实取值 `_` 被拒绝；`.`/`..`、尾随点、首尾空白、反斜杠、NUL 一律抛 `ValidationError`，不转义后继续渲染——路径型后端会把它们折叠掉，使不同 scope 落到同一物理目录甚至越出 root（issue #374）。校验落在渲染层而非写入边界：`Scope` 同时是读参数，写入边界拦不住读路径上手工构造的 scope。物理命名空间必须带版本分量 `SCOPE_NAMESPACE_VERSION="v2/"`（token 含 `/`：旧编码把五段里的 `/` 一律替换成 `_`，合法历史键首段撞不上它，新旧键空间结构上不相交），三种派生各自成形：`scope_namespace(scope)` = `v2/` + 五段 `:` 连接，供 KV/全文/向量/锁；`scope_path_parts(scope)` = `v2` 版本目录（目录分量去掉 `/`）+ 完整 scope（版本分量 + 单射五段）的 SHA-256 全长摘要（64 位小写十六进制，目录分量恒 64 字节），供本地 FS——不拼可读段、不截断也不依赖短指纹；大小写不敏感（含 Unicode 归一）的文件系统无法把不同摘要折成同一目录，跨租户隔离具备 SHA-256 的 256 位抗碰撞强度；`scope_namespace_key(scope)` 把同一组分量按「段长前缀」连写（`<len>-<part>`，如 `3-abc2-de`），供图/融合后端——`_` 拼接会让 `(org="a_b", space="c")` 与 `(org="a", space="b_c")` 复用同一图 namespace，而同一摘要分量本身已保留完整 scope 差异。**升级影响**：旧渲染把 `/`、`:` 替换成 `_`、`%` 原样保留，且不带版本分量，历史键与目录全落在旧命名空间下；新代码既不读取也不枚举它们（Redis `scopes()` 只认 `v2/:` 前缀；ES 查询带 `scope_version` term、Milvus 过滤带 `id like "v2/%"`，旧文档/旧行不命中），升级后历史数据不可见，必须先离线重命名/迁移或清空重建——归属无法确认的历史记录按隔离处理，不做有损兼容读取；被拒取值的历史 scope 升级后直接抛 `ValidationError`，属破坏性变更。Milvus 集合 `id` 主键 VARCHAR 上限按新编码最坏长度建表：`scope_namespace_max_length(scope_field_max_length) + 1 + id_max_length`，包含 `v2/:` 版本前缀、五段各 `%`/`/`/`:` 单字符最多 3 倍转义膨胀与分隔符；旧版本按旧预算建的集合不能假设可原地扩容，复用前须离线迁移到新集合或删除重建，否则边界长度物理 ID 写入会超长。ES 物理 `_id` 有 512 字节硬上限且重建索引不会放宽：完整 `v2/:<五段>:<逻辑 ID>` 超限时改用 `v2/h:<完整原始 ID 的 sha256>`（与正常格式前缀不相交），逻辑 ID 统一从文档 `_source.logical_id` 读取（`record_ids_for_units` 也拉该字段），不得从摘要反解。SQLite 文档影子索引（`SqliteDocumentShadowIndex`）的召回（`search_fulltext` / `search_vector`）与检索物化回读（`get_units(..., relax_session=True)`）默认维持严格四段等值（`org`/`space`/`user`/`agent`，仅放宽 `session`），**仅当传入非空 `space` 且完整 `KERNEL_COORD_KEYS`（`user`/`agent`/`session`）全空的纯空间 Scope**时按硬分区维（`org`/`space`）放宽主体维，杜绝空主体维或仅携带 `session` 绕过空间级授权门控造成跨用户越权；`DocumentShadowIndex.supports_strict_scope` 显式声明严格五维召回能力（缺省 `False`，`ShadowDedup` 在装配阶段校验并拒绝未声明支持的实现，避免运行期静默降级），写入去重传入 `strict_scope=True` 走完整五段等值与向量预过滤；点查（`relax_session=False`）、`find_unit_ids_by_content_hash` 与 `list_units` 仍维持严格五维等值隔离。
17. **标识唯一性分层**：非空 Space id 在 Space 资源注册表中全局唯一；MemoryUnit 与常规 KV 记录以完整 Scope 内的 ID 定位。当前 SQLite 文档影子索引以 unit_id 为整库主键，写入时拒绝同库重复 ID。
18. **SSL 声明即生效**：接外部后端的实现统一接受 `ssl_verify` / `ssl_ca_cert` 两个装配参数（默认关闭）。`ssl_verify` 只表示**是否校验服务端证书**，不负责开启加密——加密开关落在连接串上（`rediss://` / `https://` / `sslmode=`）。开启后不得静默降级：缺证书、连接串仍为明文、或连接串自带会覆盖本设置的 TLS 参数，一律在**装配阶段**报错。
19. **KV 是层级真源**（已实现）：序列化 `MemoryUnit.hierarchy` 与 unit
    一同存入 KV。当前契约不新增 hierarchy Store，也不把父子包含边双写到 GraphStore；
    若未来迁移到独立边存储，必须先修订本 spec 和 S07 的数据模型契约。
20. **层级索引是派生物**：VectorRecord/Document 的 hierarchy metadata 必须能够从 KV
    中的 `MemoryUnit` 全量重建；索引丢失或不一致时以 KV 为准。
21. **GraphStore 边界明确**：GraphStore 表示关联和多跳关系，不表示 hierarchy containment；
    `HierarchyRef.parent_id/child_ids` 不投影为图边。
22. **CRUD 不级联层级关系**：KVStore 的 insert/update/delete 只作用于指定 key。删除父或子
    不会自动改写其他 unit；父子双向边维护、剪枝与修复由 construction/control 调用显式
    CRUD 完成。GraphStore 删除节点时清理关联图边的既有语义不适用于 hierarchy。
23. **Storage capability 唯一来源**：能力集合只包含 KV/VECTOR/FULLTEXT/GRAPH/FUSION/FS/ENTITY/MARKDOWN/DOCUMENT_SHADOW
    （ENTITY 为 F07 新增第七席；MARKDOWN/DOCUMENT_SHADOW 为 F08 新增第八、第九席，按配置
    声明装配，见 F08-document-memory.md）。capability 与 `has_*()` **同源于端口表**——某类存储只要有
    任一端口可用即拥有该 capability，二者不会分叉；
    `has_*(name)` 由集合/命名端口表推导，未声明端口访问抛 `UnsupportedStorageCapabilityError`。
24. **端口单一入口且全量自动**：每个 capability 一对 `xxx(name="default")` / `has_xxx(name="default")`
    方法（无 property 快捷方式、无 `*_port` 后缀双入口）；九类 `*_store` 命名空间下**所有**
    具名实例（含 `default`）**声明即端口**，端口名即实例名（encrypted KV 的明文 raw 若以具名
    声明会随之暴露，raw 推荐在 kv 实例 params 内 inline 声明）；上层不得绕过
    `StoreManagerProducer` 直接解析 Store 具名实例。
    **manager params 不再用 `<ns>_store` 引用键决定默认端口**：`default` 只是端口表中名为
    `"default"` 的普通实例。理由是配置合并为实例级整体覆盖（`AssemblyContext.merged` 按实例名
    update 整个 `RawSpec`，无 params 深合并），部署一旦覆写 `store_manager.default.params`
    就须全量抄写其全部键，漏一个即静默丢能力。**代价**：manager params 里 inline 声明 Store
    （`kv_store: {target: ...}`）的写法失效，后端一律经命名空间声明。
    端口表的值必须非 None——builder 返 None（增强层未配即降级）的实例在
    `_collect_ports` 统一丢弃。管理面**不校验任何 capability 的必需性**——它只如实报告
    装配出的能力，「哪类存储不可或缺」是消费方的约束（数据面缺 KV 真源时，其领域方法自会
    抛 `UnsupportedStorageCapabilityError` 并指明缺失端口）；两条入口据此行为一致。
25. **检索路径独立于 capability**：`DomainStore` 提供 recall/recall_and_get/retrieve，并以
    实例级稳定的 `preferred_retrieval_pipeline()` 选择首选入口；路径值不加入 capability。
26. **统一授权不可绕过**：`DomainStore` 领域接口和 `StoreManager` 暴露的 Store 代理端口都先执行
    `StorageSecurity.authorize`；默认 AllowAll 可省略 access。Store 自身 `security` 表示数据保护。
    **ENTITY 端口的授权适配**（`_AuthorizedEntityStoreProxy`，与通用代理分开实现）：
    `find_by_entity_text_hash` / `find_by_linked_memory_id` → `SEARCH`；`execute_operations`
    → 按 batch 内 op 类型派生动作集逐个授权（`INSERT`→ADD、`LINK`/`UNLINK`/`UNLINK_UPDATE`→UPDATE、
    `DELETE_IF_EMPTY`/`DELETE`→DELETE；空 batch 零授权，因为它不执行任何动作）；整批先授权、
    全部通过才执行；`ensure_index` → `ADMIN`。交给 `authorize` 的 Scope 是方法首参的**真实
    Scope**（契约 v2 起，不再由 `space_id` 有损近似）。

个人对话遗忘使用独立的批量条件写能力。非文档真源的授权 KV 端口支持
`compare_and_swap_many(writes)` 和显式传入归属域的调用，均逐项校验各 Scope 的写权限。
不具备批量原子比较写入能力时拒绝该操作。该能力不改变公开条件删除的声明。

26.1 **条件删除能力**：`DomainStore` / 引擎可实现 `supports_conditional_delete() -> bool`（默认 False）。为 True 时，`DeleteSelector.expected_digests` 的摘要比较与删除必须在同一事务内完成；不一致的单元不删除，`delete` 只返回实际删除的 ID。为 False 时收到非空 `expected_digests` 应拒绝，而不是退化为无条件删除。
27. **写接口覆盖范围由实现决定**：`DomainStore.add`/`update`/`delete` 落成哪些索引形式取决于该
    实现的能力，调用方不得假定「只写记忆本体」。`IndexWriteMode` / `IndexRemoveMode` 表达调用方
    意图，能否拆分由实现按自身能力决定——不具备检索索引能力的实现在 `RETRIEVAL_ONLY` /
    `SOFT` 时为空操作。差额由 IndexBuilder 补齐，匹配关系由装配期约定保证。
28. **正排的 key 方案与编解码是跨层共享契约**：`memory_key` 与 `memory_codec` 归口
    `common.type_def`，写侧在 `ForwardIndexBuilder` 与 `KVLifecycleManager` 回写、读侧在
    `DomainStore.get`/`list` 与 `load_units`/`list_units` helper，`KVStore.list`
    本身也按 `MEMORY_KEY_PREFIX` 扫描。这是正排作为唯一需要**两向投影**的索引形式的固有代价：
    实现分居两层，靠这对共享契约对齐。
29. **命名数据面使用受管 Store 集**：`manager.domain_store(name)` 的多套命名数据面可分别选择
    受管真源 KV 端口与检索 profile（`preferred_retrieval_pipeline` + recallers 组合）；同名多次调用返回同一实例。
    跨 Store 集的整栈切换走 config/F02 Routing（`store_manager.active`），不属命名数据面语义。
30. **所有 XXXStore 获取经 StoreManager**：消费者不直接调 Store Producer 解析具名后端
    （F07 起 `EntityStore` 一并纳入——写入侧 `HybridIndexBuilder` 与召回侧 `KeywordRecaller`
    改经 `manager.entity(name)`，`EntityStoreProducer.dep` 旁路移除，读写共享同一实例由
    manager 保证而非配置纪律）；
    端口选择键（`params.kv_store` / `vector_store` / `entity_store` / ... / `domain_store`）的值是 manager 端口/
    数据面名（仅字符串，inline dict 拒绝）。`CloudEngine` 的 MemoryUnit 点读、列表/全量扫描
    与 Scope 枚举注入 DomainStore，并通过 `get` / `list` / `scopes` 访问；`InMemoryEngine`、
    原始消息、LifecycleManager、EvolveJob、MiddleToLongJob 等 KV 专用场景仍直接使用
    KVStore 端口。DomainStore 同时服务 CloudEngine 的 MemoryUnit 读取、检索路径
    （PipelineRetriever）与一体化写路径（UnifiedIndexBuilder）。
31. **health 聚合覆盖全部已声明端口**：增强层的降级发生在**装配期**（builder 返 None →
    无该 capability → 消费方跳过），不在探活期；端口一旦声明且构造成功，后端不可达就应让
    `manager.health()` 报错，不给任何 capability 开健康豁免。运行期容错仍由消费方各自的
    try/except 承担（entity 后端故障不影响正排/倒排/向量的写入与召回）。
    **部署注意**：把 `health()` 当 liveness probe 的部署，增强层后端抖动会触发重启；
    建议用作 readiness，或在部署侧区分 required/optional 探活。

## 接口契约

### 部署依赖加载时机

配置选中的 ES 全文、ES 实体、Milvus 向量及 `milvus_graph` 融合后端在同步装配阶段
预加载 ES/Milvus 客户端依赖（融合后端的图依赖仍惰性加载），
避免长命服务首次请求在线程池中冷加载原生库；未选中的后端不因此引入部署依赖。
预加载只导入模块，不建连、不建索引/集合；客户端连接及索引初始化仍为首次使用时执行。
依赖导入或原生库加载失败在装配阶段以 `BackendError` 报错并保留原始异常链。
ES 实体未配置 hosts/endpoint 时仍关闭该端口，不要求安装客户端。
直接构造 Store 的手工接线仍保留惰性导入语义。
这是将运行期冷加载前移到启动期的缓解措施，不代表已定位或修复 Windows loader
底层慢加载机制；部署应为启动依赖加载保留时间。

### Elasticsearch 服务端版本兼容（F11）

ES 全文与 ES 实体后端的服务端兼容范围是 **7.10.x ~ 8.x**（支持矩阵见
`docs/features/storage/F11`）。elasticsearch-py 7.x 与 8.x 是互斥大版本，
同一环境只能装其一，后端按装配期解析的 api 风格走双调用路径：

- 配置项 `api_style` 取值 `auto | 7 | 8`，**缺省默认 `"8"`（不探测、装配
  零网络依赖）**——存量 8.x 用户不配置时行为与本特性之前完全一致，不引入
  "装配期 ES 必须可达"的新启动约束；连接 7.10.x 集群需显式配置 `"7"` 或
  `"auto"`。`7` 走 7.x 客户端适配（`Es7Client`），`8` 走 8.x 官方客户端
  直连。风格是实例装配期属性，晚绑定换 hosts 沿用已定风格（同实例换地址
  语义，不跨大版本重评估）。
- 显式 `auto` 在装配期经独立 httpx `GET /` 读取服务端 `version.number`
  大版本路由（探测不经过 elasticsearch-py，避免 8.x 客户端对 7.10 的
  product check 偏倚）：探测请求**按序尝试全部 hosts**（与
  elasticsearch-py 的多 host 轮询语义对齐）并**携带已配置的
  username/password/api_key**（供启用 x-pack 安全的集群通过探测）；
  凭据被拒（401/403）、全部节点不可达、或探测到大版本小于 7（ES 6.x /
  OpenSearch 等兼容服务）均装配期报 `BackendError`，错误信息提示可
  显式配置 `api_style` 跳过探测，不静默选默认、不静默路由。显式 `7`/`8`
  信任声明，不做探测（装配零网络依赖）。
- 显式 `auto` 的探测是**装配期唯一的例外网络调用**（每个 host 至多一次
  GET、各 10 秒超时）——不建立客户端连接、不校验索引可用性，上节「客户端
  连接及索引初始化仍为首次使用时执行」的惰性语义与 `health()` 的探活语义
  均不变；缺省与显式 `7`/`8` 完全无装配期网络调用。
- 选定风格后校验已装 elasticsearch-py 大版本与之一致，不一致装配期
  fail-fast，报错携带安装指引（连接 7.10 集群装 7.17.x，8.x 集群装默认
  8.x）；装错大版本不存在静默回退路径。
- 7.x 路径的 Store 行为契约（scope 隔离、CRUD 语义、FilterExpr 编译、
  bulk 幂等、索引映射与校验、SSL 装配期强制）与 8.x 路径一致；调用面
  翻译的差异由 client 适配层吸收（含 `http_auth` 认证、body 风格
  search/mget/bulk、NDJSON 组装、analyze/mget 的 7.x 参数接受面差异）。

Milvus 向量后端在集合初始化（存在检查、建集合、异步建索引及状态轮询、异步装载与就绪轮询）中复用有限正数 `load_timeout`（默认 30s）作为共享截止时间：各步按剩余时间传入正整数秒 RPC 超时以消除无 deadline 无限悬挂并兼容 `pymilvus>=2.4` 重试总时限判定，预算耗尽停止发起下一轮（单次 SDK 辅助方法内部若含多跳 RPC 则各自受当次剩余预算约束）；建集合与建索引（`sync=False`）、装载（`_async=True`）拆步由存储层负责等待，已有集合先直接装载、仅遇明确缺索引错误再按 `vector` 字段检查（缺失则补建、已有未完成索引则等待就绪后再装载），轮询仅容忍索引暂不可见与集合尚未载入（`code=101`）状态，权限/参数/超时等异常立即上抛。初始化失败（含取消/中断）须保留底层异常、释放建连锁、关闭未发布的局部连接且不缓存未就绪客户端；服务恢复后同一 Store 可重试完成初始化与写入。

Milvus 运行期读写在连接别名丢失时重连，集合未载入（`101`）时在原连接上重载。
每次操作（批量检索按分块）通常最多重试一次。若首次 `101` 返回时其他请求已更换客户端或完成重载，
本次跳过重载并直接重试。仅当这次重试仍报 `101` 时，才重新判断是否需要重载并做最后一次尝试，
总计最多尝试三次。连接丢失或混合故障不增加重试次数。分区未载入（`201`）、权限错误和超时等不触发重试。
`insert`、搬迁插入及 `update` 每次尝试都在同一客户端上完成预检与写入，恢复后按原一致性级别
重新预检（搬迁固定 `Strong`）。进入原生 `insert` 后仅明确的 `ConnectionNotExistException`
允许重试，`101` 或提交状态不明时直接报错。原生 `upsert` 始终不预读。
`health()` 仅在别名丢失时重连，重建失败不缓存未就绪的客户端，普通探活超时保留缓存。
探活失败统一抛 `HealthCheckError`。

### StoreManager（管理面，`store_manager.py`）

| 类别 | 接口 | 语义 |
|---|---|---|
| 端口 | `kv/vector/fulltext/graph/fusion/fs/entity/markdown/shadow_index(name="default")` 及 `has_*(name="default")` | 暴露经过统一授权代理的完整 Store 契约；单一入口（无 property、无 `*_port` 后缀）；未声明端口抛 `UnsupportedStorageCapabilityError` |
| 数据面 | `domain_store(name="default")` / `has_domain_store(name="default")` | 取命名数据面实例；实现需缓存（同名多次返回同一实例） |
| KV 真源领域门面 | `domain_store_for_kv(name="default") -> DomainStore` | 绑定指定受管 KV 端口及 MemoryUnit codec，保留领域与端口授权；不继承默认数据面的 KV 选择、文档模式或召回配置，不注册/替换具名数据面，不承诺实例缓存；未实现时抛 UnsupportedStorageCapabilityError，公共基类不选择具体数据面实现 |
| 能力 | `capabilities()` | 返回不可变标准端口能力集合 |
| 横切 | `security` / `health()` | 统一授权入口并聚合全部命名端口的健康检查 |

`CompositeStoreManager` 是默认实现（组合九类 Store + 端口表 + `_AuthorizedStoreProxy`，
ENTITY 端口用 `_AuthorizedEntityStoreProxy`），提供两条入口：`__init__` 收**已构造的 Store
实例**（手工接线与测试路径，每类接单实例或 `{name: store}` 端口表）；`from_config(config)`
从装配配置内部构造全部 Store 与全部命名数据面（装配路径，注册的 `_build` 即其一行封装）。
数据面在 manager 自身就绪后逐套构造——`domain_store_target` 为 `composite`（默认）时经
`CompositeDomainStore.for_manager(manager, ds_config)` 直接构造，该方法内部一次完成
profile 派生、召回路组装与绑定；其余 target 走 `DomainStoreProducer`（自带检索路径，
不装召回路）。两种情形都经 `bind_domain_store(ds, name)` 注入。
数据面的真源读写与 control 面走同一条路径——经 `manager.kv(name)` 端口（授权代理在内）：
领域方法先按 `memory_unit` 授权、端口再按 `kv` 授权，两层 resource 不同，分层授权是预期
语义；管理面不提供绕过代理的原始端口出口。该 `name` 由装配期 `resolve_name(ds_config,
"kv_store")` 指名（与其余消费方同一套选择键机制），不在运行期硬编码 `"default"`；
该 `name` 与其余数据面参数一样声明在 `domain_stores.<name>` 里。`StoreManagerProducer.TOP_NAME = "store_manager"`（F07 起从 `storage` 更名）；统一
manager 以 target 自注册，默认 `composite`。

**全局唯一 manager（F07）**：进程内共享一个 StoreManager，由 `globals.store_manager` 指名
（值 = store_manager 命名空间下的实例名）。`StoreManagerProducer.resolve(config)` 按
params 显式覆盖 → `globals.store_manager` → `"default"` 三级链解析；未声明实例名抛
`ValidationError`，不做匿名兜底构建。消费者不再逐个声明 `storage` 引用。

**数据面装配参数归位（F07）**：`store_manager.<inst>.params` **不承载任何数据面配置**——
九类端口由命名空间全量聚合（声明即端口），与 params 无关。数据面的全部装配参数住在
`store_manager.<inst>.params.domain_stores: {<name>: {...}}`：`preferred_retrieval_pipeline`
/ `kv_store` / `domain_store_target` / 七个 `*_recaller` 选择键。`default` 可显式声明且
**必建**（整段缺省时按全默认构造）。

**继承规则只有一条，对所有键统一生效**：`default` entry 是 base，命名 entry overlay 在其
上，再经 `ComponentConfig.get` 回退 `globals`（`vector_enabled` / `graph_enabled` /
`layers_index_enabled` 等跨切面开关走这条）。base 是必需而非便利——`Factory.dep` 读
`config.params` 直读不回退 globals，命名 entry 漏掉 `*_recaller` 键会让 `dep` 落到
`cls.build(default, {}, ctx)` 匿名新建一套不共享的 recaller，装配不报错、退化全静默。

**消费者具名选择键**：`resolve_name(config, key)` 统一读取——键名与命名空间一致
（`kv_store` / `vector_store` / `fulltext_store` / `graph_store` / `fusion_store` / `fs_store` /
`entity_store` / `domain_store`），值必须是 manager 端口/数据面名字符串（params 直读不回退
globals，inline dict 拒绝），缺省 `"default"`。注意与跨切面开关的读法不对称：`entity_enabled`
走 `config.get`（回退 globals，表达"要不要用"），端口选择键走 `resolve_name`（params 直读，
表达"用哪个端口"）；二者是 AND 关系且 `entity_enabled` 优先短路。

### DomainStore（数据面，`domain_store.py`）

| 类别 | 接口 | 语义 |
|---|---|---|
| 领域操作 | `add/update(..., mode: IndexWriteMode = ALL)` / `delete(..., mode: IndexRemoveMode = HARD)` / `get` / `get_for_recall` / `list` / `scopes` | 操作或枚举 MemoryUnit 真源；get 保序并省略缺失，get_for_recall 供检索物化按召回同口径批量回读（默认委托 get），list 返回 items 与 count |
| 检索适配 | `preferred_retrieval_pipeline()` / `recall` / `recall_and_get` / `retrieve` | 供 Retriever 选择 recall/get/rank 三步的组合位置 |
| 横切 | `security` / `health()` | 委托 manager 的统一授权与聚合健康检查 |

`CompositeDomainStore` 是默认实现。一体化实现可以只实现领域和首选检索入口；只有完整提供
某个标准 Store 契约时才在对应 manager 上声明 capability。

`bind_recallers` 仅落 `CompositeDomainStore`（手工/测试接线口；装配路径由 `for_manager` 内部调用），不下沉 `DomainStore` ABC；
`RoutingDomainStore` 不实现（active 切换语义要求各预装实例装配期各自绑定）。

**写接口的覆盖范围是实现相关的**：`add`/`update`/`delete` 的语义是「按该实现的能力落地」，
而非「只写记忆本体」。`CompositeDomainStore` 不持有 Chunker/Embedder，无投影能力，故只落本体；
一体化平台可在一次 `add` 内建立全部索引形式。差额由 `IndexBuilder` 补齐，两者的匹配由
**装配期约定**保证（见 S05 不变量 15），不引入运行时能力协商。

两个枚举把调用方意图透传到实现：`IndexWriteMode`（`ALL` / `FORWARD_ONLY` /
`RETRIEVAL_ONLY`）表达写入范围，`IndexRemoveMode`（`SOFT` / `HARD`）表达删除语义——
`SOFT` 软删除只移出检索索引（search/recall 不再召回），本体保留、get/list 仍可读。
`UnifiedIndexBuilder` 原样下传，不代实现判断；不具备检索索引能力的实现在
`RETRIEVAL_ONLY` / `SOFT` 时为空操作，而 `FORWARD_ONLY` 时应**至少保证本体被写到**——
多刷新一次检索索引无害，漏写本体则丢数据。

**原文**（对话消息）不属于存储层的领域范围：它既非 MemoryUnit 真源也非索引，不建索引、
不参与检索，仅供构建层做指代消解与语境补全，条数上限由写入方维护。故不占存储层接口——
构建层注入一个独立的 `KVStore` 直接读写（见 [construction/F07](../features/construction/F07-memory-write-entry.md)）。

### Recaller（数据面检索适配器，`domain_store_impl/recaller.py`）

单路召回算子。一个 Recaller 对应一条召回通道，消费 `ParsedQuery` 中本通道需要的字段，
经 `StoreManager` 的对应命名端口召回候选。

| 方法 | 签名 | 语义 |
|------|------|------|
| `channel` | `() -> RecallChannel` | 返回本召回路对应的通道 |
| `recall` | `(scope: Scope, query: ParsedQuery, top_k: int) -> list[ScoredUnit]` | 在 scope 范围内本通道内召回 top-k 候选 |
| `health` | `() -> None` | 存活探测；健康返回 None，否则抛异常 |

**归属在存储层而非检索层（F07）**：生产链路里 Recaller 实例的唯一消费方是
`CompositeDomainStore`，`PipelineRetriever` 只按 `preferred_retrieval_pipeline()` 委托数据面的
`recall` / `recall_and_get` / `retrieve`，不持有召回路。故契约与实现都在
`storage/domain_store_impl/`，且**不继承** `RetrievalOperator`——自描述的 `operator_type()`
对一个不进检索算子表的组件没有意义，`RetrievalOperatorType` 相应不含 `RECALLER`。
`RecallerProducer.TOP_NAME` 仍是 `recaller`：YAML 命名空间与注册名不变，注册随
`storage.bootstrap.register_backends` 触发。

**装配**：`CompositeDomainStore.for_manager(manager, ds_config)` 内按能力开关
（`vector_enabled` / `graph_enabled` / `layers_index_enabled`，`config.get` 回退 globals）与
`domain_stores.<name>` 的七个 `*_recaller` 选择键同步组装，构建期 fail-fast。手工/测试接线
走 `bind_recallers`（同一实例不允许绑定两套不同 recaller）。

`scope` 是 `Recaller.recall` 的显式第一入参，不随查询对象携带、不混进 `filters`——与
S04 的「scope 是独立轴」同一条铁律。召回分数统一「分越大越相关」，chunk→unit 归并由
同目录 `unit_aggregation.aggregate_to_units` 按 `metadata['unit_id']` 取 MaxP。


### 共享读 helper（`kv.py::load_memory_unit` / `load_units` / `list_units`）

`load_memory_unit(raw, scope=..., key=...)` 是字节级损坏的隔离口：`loads` 保持严格 UTF-8，`UnicodeDecodeError` 记 warning（含脱敏 scope、可见 MemoryUnit id、字节数和异常类型）并返回 `None`，调用方同其他非 MemoryUnit 记录一样过滤。`load_units` / `list_units`、DomainStore `get` / `list`、`UnitReader` 与 KV list 兼容实现都经它读取；get/list 对存在但不可解码的记录按缺失省略，search/recall 不因单条坏记录中断。

`load_units(kv, scope, unit_ids) -> list[MemoryUnit]`：按 unit_id 从 KV 真源点读
MemoryUnit 列表（`memory_key` + `loads`）——缺失省略、按输入顺序返回、重复 id 各自返回、
不做任何过滤/复核（lifecycle/valid-time 判定属调用方职责）。

`list_units(kv, scope, *, offset, limit, memory_types, filters, extensions) ->
tuple[list[MemoryUnit], int]`：列表读的对称件——`kv.list` + 逐条 `loads` 反序列化（非
MemoryUnit 记录自然过滤），返回 `(items, count)`；过滤/计数/分页语义全部由 `KVStore.list`
契约承担，helper 不做二次过滤。

两者供 InMemoryEngine、Dedup._load_unit / Governor._find / Evolver 源读 / KeywordRecaller
实体扩展等纯按 id 点读场景，以及 LifecycleManager sweep、EvolveJob/MiddleToLongJob
候选拉取等 KV 专用列表场景共用。CloudEngine 的 MemoryUnit 点读、全量扫描和分页 list
改经 DomainStore 的 `get` / `list` / `scopes`，不再调用这些 helper。

### BaseStore（基类，`base.py`）

```python
class StoreType(str, Enum):
    KV / FULLTEXT / VECTOR / GRAPH / FUSION / FS / ENTITY / MARKDOWN / DOCUMENT_SHADOW / PRIVACY

class BaseStore(ABC):
    def store_type(self) -> StoreType  # 自描述
    def health(self) -> None            # 存活探测：健康返回 None，否则抛 HealthCheckError
    @property
    def security(self) -> StoreSecurity # 后端数据保护模块；默认 passthrough
```

### KVStore（`kv.py`）

`auxiliary_key_max_chars: int | None` 声明辅助键的字符上限，默认值为 `None`。
Schema 实体属性索引在未声明上限或上限至少为 175 时继续写十六进制成员键。
上限为 154 至 174 时，仅将单元 ID 的完整 SHA-256 摘要改用无填充 Base64url 编码。
上限低于 154 时，索引在开始变更前报告错误，仍允许显式失效。该约定不改变
`/memory/` 主记录键、Scope、实体前缀、指针、排除项和完成标记。

扫描兼容两种末段并按单元 ID 去重。在可容纳两种格式的存储上，移除归属时还会检查并
清理已有的短键。长度受限的存储只寻址短键。分片 KV 的辅助键上限由透传存储决定。

键值存储，统一 CRUD + MemoryUnit 列表查询 + 范围枚举。

| 方法 | 签名 | 语义 |
|------|------|------|
| `insert` | `(scope, key, value: bytes, ttl=0.0) -> None` | 在 scope 下新建 key；已存在时报冲突 |
| `update` | `(scope, key, value: bytes, ttl=0.0) -> None` | 覆写 scope 下已有 key；不存在时报缺失 |
| `delete` | `(scope, key) -> None` | 删除 scope 下的 key（幂等） |
| `get` | `(scope, key) -> bytes` | 读取 scope 下 key 的值；不存在时报缺失 |
| `mget` | `(scope, keys: list[str]) -> list[bytes]` | 批量读取 scope 下多个 key 的值；返回与 `keys` **按下标一一对应**。缺失语义与 `get` 一致：任一 key 不存在即抛 `NotFoundError`，不静默省略。一次召回省去逐条 `get` 的接口往返。**不去重、按位置返回**：调用方可传重复 key，各下标独立返回该 key 的值（语义同 Redis `MGET`）；重复 key 的去重由调用方负责，本接口不做 |
| `mget_for_recall` | `(scope, keys: list[str], *, authorize_owner=None) -> list[tuple[Scope, str, bytes]]` | 仅检索物化使用，按 `scope_dims(scope)` 的层级包含语义读取候选键，返回完整落盘 Scope、逻辑 key 和值。缺失、过期键省略，每个完整 Scope 与 key 的组合仅返回一次，顺序不保证；空候选不访问后端。非空维等值，org 非空时空 space 仍是硬分区；显式 session 不放宽。普通 CRUD、mget 与 list 不受影响 |
| `exists` | `(scope, key) -> bool` | 返回 scope 下 key 是否存在 |
| `list` | `(scope, *, offset=0, limit=100, memory_types=None, filters=None, extensions=None) -> KVMemoryListResult` | 查询 `/memory/` MemoryUnit；先执行 `memory_types AND filters`，再精确计数、稳定排序和分页 |
| `scan` | `(scope, prefix="") -> list[tuple[str, bytes]]` | 扫描完整 scope 下的全部 (key, value)，prefix 按区分大小写的字面前缀匹配，通配符不具有特殊语义；不得读取其他 scope 或不匹配前缀的值；顺序由实现定义 |
| `scan_prefix` | `(scope, prefix, *, limit) -> list[tuple[str, bytes]]` | 可选有界原始记录查询：同一完整 Scope 内按字面前缀匹配未过期键，最多读取 limit 条，不物化其余值；顺序不保证。非正上限返回空列表。未支持时明确拒绝 |
| `scopes` | `() -> list[Scope]` | 枚举本存储中已用过的全部 scope |
| `backend_info` | `() -> tuple[str, str \| None]` | 自描述当前生效的 KV 后端及可用的本地路径。默认使用实现类名。缺少可报告的单一本地路径时返回 `None`。该查询无需建立连接，返回值不含连接 URL 和凭据 |
| `supports_shared_records` | `() -> bool` | 配置相同物理资源时，独立进程能否共享记录。缺省采用已有持久资源标识或持久原子记录声明；插件可显式覆盖。路由、加密与隐私包装沿用底层判断。部署仍需为各副本挂载同一文件或指定同一数据库。 |
| `supports_compare_and_swap` | `() -> bool` | 可选原子条件写能力；默认 False，不增加第三方插件的必填抽象方法 |
| `compare_and_swap` | `(scope, key, expected: bytes \| None, value: bytes \| None) -> bool` | 原子比较并替换；expected=None 表示不存在，value=None 表示删除；不匹配返回 False，后端失败抛异常 |
| `supports_lease_renewal` | `() -> bool` | 可选的摄入批量条件续租能力，默认 False |
| `renew_leases` | `(keys: list[tuple[Scope, str]], *, ttl: float, deadline: float) -> list[LeaseRenewal]` | 一个物理库的单轮续租，逐键原子判活并延长 TTL，按输入位置返回 |
| `supports_remaining_ttl` | `() -> bool` | 声明支持读取剩余 TTL，默认 False。读取受支持的键不清理过期记录 |
| `max_value_bytes` | `int \| None`（属性） | 可选声明单个 value 的**物理落盘**上限（字节），默认 `None` 表示不设上限。只描述落盘字节，不含上层编码膨胀：按该上限规划容量的调用方须自行预留信封与 base64 开销。包装层按最紧的底层上限收窄——加密包装扣除 ENC1 信封预留，分片路由取各物理存储与 passthrough 的最小值，未声明上限的层不参与收窄。 |
| `remaining_ttl` | `(scope, key) -> float \| None` | 剩余 TTL（秒），永久记录返回 0.0，缺失或过期返回 None，默认未实现也返回 None |

**ttl** 单位为秒（float），`0` 表示永不过期。

非文档 `DomainStore.get_for_recall`、`recall_and_get` 和 `retrieve` 共用此检索批读，
数据面按实际存储 Scope 解码并核验 MemoryUnit 的 Scope 与 ID，省略坏记录；恢复输入
ID 的顺序与重复项。候选仅携带 ID，若同一 ID 对应查询范围内多个有效完整 Scope，
省略该歧义候选，不能按后端返回顺序任取。文档模式继续使用影子索引的既有召回匹配语义。
检索批读先按请求 Scope 执行 KV GET 授权，再通过 authorize_owner 回调核验实际归属，
回调类型为 Callable[[Scope], None]，拒绝须传播权限异常；后端必须在读取或解密正文前
完成归属校验，沿用请求的 access。PostgreSQL 可先读候选坐标，再按已授权完整 Scope
精确回读，不能因并发插入引入未经授权的归属。非文档 get_in_shards 的定位与回读均按
完整 Scope 精确匹配，不纳入其他会话的同 ID。兼容实现可以枚举命名空间后先按 Scope 筛选，
仅精确点读选中命名空间内的候选键，不枚举其他范围的值，也不向调用者暴露全局枚举。
加密包装必须以每条记录的完整落盘 Scope 和 key 解密，不能使用层级查询 Scope 构造 AAD。

条件写按完整 Scope 隔离，过期值等同不存在，空 bytes 不等同不存在；成功替换清除
TTL。未声明能力的后端拒绝调用，禁止用无锁 get/update 模拟原子性。加密包装层比较
逻辑明文并在底层对原密文执行条件写，不得只比较明文后无条件覆盖。隐私业务 KV
包装层拒绝对 `/memory/`、`/messages/` 使用此方法绕过正常保护流程；其他键透传。
分片路由对透传键（如 `/ingest/*`）把共享记录能力、CAS、批量续租、TTL 查询和协调绑定委托
给 passthrough。CAS 拒绝 `/memory/` 和 `/__shard_placement/`。分片路由层的 TTL
查询只覆盖透传键，搬迁仍通过实际分片存储读取记忆 TTL。
任务库协调绑定固定本次操作的路由端口与实际连接配置，包括 SQLite 路径、Redis URL 或
主机参数、PostgreSQL DSN 和目标表。嵌套绑定沿用外层快照。后续操作发现连接指纹变化时
拒绝旧绑定，须重新装配。协调标识不得暴露连接凭据。
后台摄入监控可通过 `kv_call_timeout` 指定等待秒数。Redis 限制每次建连与套接字等待，
PostgreSQL 限制从池中获取连接和执行查询的合计时间，MySQL 和 MariaDB 把该预算折算成绝对期限，
同时收紧取连接槽位、`innodb_lock_wait_timeout` 与套接字收发等待（取 `min`，不放宽部署方
配置的更紧上限），事务退出前复原驱动配置。前台调用保留原驱动配置。
SQLite 在实例锁内完成 TTL 读取和过期判断，过期检查不发 DELETE；
摄入相关的查询、存在性判断、删除与事务操作把 SQLite 驱动错误归一为 BackendError。
SQLite 的缺失比较且无替换值只检查活跃记录，写锁内续租不恢复已过期记录。

#### 摄入租约

`renew_leases` 只接受 `/ingest/leases/<job_id>`。job_id 唯一且同一键不得重新起租。
ttl 以秒计，须能表示为正毫秒。deadline 是调用进程的绝对单调时钟秒数，从调度、
资源绑定、逐项 UPDATE 授权到锁等待、连接、执行和结果返回共享该预算。空输入返回空列表。
按完整五维 Scope 和 key 去重并按原下标返回。单键结果可独立不同。

| 结果 | 含义 |
|---|---|
| RENEWED | 带有效 TTL，在存储端原子延长到至少目标期限，保留更长的有效期，值和密文不变 |
| LOST | 缺失、已过期或无 TTL，不创建、不复活 |
| RETRY | 暂时无法确定，如遇 PostgreSQL 被跳过的可见行，不延长本地执行期限 |
| DENIED | 该项被明确拒绝，授权代理不将它交给底层，其他获准项仍可续租 |

授权服务异常、预算耗尽和提交结果未知等整批故障抛 BackendError。若故障前已有明确的
授权拒绝，代理保留这些项的 DENIED，其余未确认项返回 RETRY 并记录故障。迟到结果
不能延长本地期限，明确拒绝仍须停工。不能用逐键普通 update
或全成全败的 compare_and_swap_many 代替。第三方插件可继承 LeaseRenewingKVStore 复用
校验、去重与顺序还原，实现底层集合操作。未适配插件仍可用于单实例 CRUD。

PostgreSQL 按主键跳过锁冲突行，锁后用数据库实时时钟判活。未锁中项通过普通快照查询
区分可见与缺失。单节点 Redis 默认用 Lua 检查正 PTTL，关闭脚本或明确遭拒后用 WATCH 监视整批键，
仅对正 PTTL 且短于目标的租约提交 PEXPIRE。回退和竞争重试共用原 deadline。
Redis 摄入键沿用版本化 Scope 编码，冒号和斜杠可逆转义，单独的下划线保留给空维度。
SQLite 在同一写事务中用连接私有临时表暂存去重的租约键，取得实例锁和数据库写锁后，
以同一时刻判活并批量更新，提交前清空临时键。后台 get、exists 和 remaining_ttl 的实例锁等待、
数据库锁等待与可能触发的过期清理共用单次调用预算，操作结束恢复原 busy_timeout。
Redis 前台和监控连接读取 KV 值均返回 bytes，忽略 URL 中的 decode_responses 参数。
SQLite 资源标识按实际打开路径规范化，字面
`~` 不展开。旧分片登记与实际路径冲突时拒绝自动重绑，须在维护窗口核对原文件及拓扑。

#### EncryptedKVStore（`kv_impl/encrypted_kv_store.py`）

`encrypted` 是 KVStore 装饰器实现，用于把加密能力透明套到任意 raw KV 后端之上。

| 方法 | 行为 |
|------|------|
| `insert` / `update` | 构造 `CryptoContext(scope, purpose, object_id, format_version)` 与 AAD，调用 `CryptographyProvider.encrypt` 后写入 raw KV |
| `get` / `scan` / `mget` | 从 raw KV 读取密文字节，调用 `CryptographyProvider.decrypt` 后返回明文字节；任一解密失败抛 `BackendError`，不跳过坏数据。`mget` 委托 raw 一次性批量取密文（raw 缺失即抛 `NotFoundError`）后**逐项解密**——AAD 绑定 scope+key+purpose，各 key AAD 不同，不能批量统一解密 |
| `list` | 扫描目标 Scope 的 `/memory/` 密文并逐条解密，再执行统一过滤、计数、排序和分页；不调用 raw KV 的 `list` |
| `exists` / `delete` / `scopes` | 直接委托 raw KV，不读取或改写 value |

装配参数：

| 参数 | 语义 |
|------|------|
| `raw_kv_store` | 必填，指向被装饰的 raw KVStore 具名实例或内联配置；不得指向当前 encrypted 实例自身 |
| `cryptography` | 必填，指向 `common.security.cryptography.CryptographyProvider` 具名实例或内联配置 |

AAD 版本当前为 `1`，绑定 `scope(org/space/user/agent/session)`、KV `key` 与 `purpose`。`purpose` 由 key 前缀推导：`/memory/` 为 `memory_unit`，`/messages/` 与 `/trajectories/` 为 `raw_message`（轨迹记录与对话原文同为「对话原文」性质，含用户消息明文），其他为 `kv_value`。

### FulltextStore（`fulltext.py`）

全文倒排索引存储，统一 CRUD + 关键词检索。

| 方法 | 签名 | 语义 |
|------|------|------|
| `insert` | `(scope, docs: list[Document]) -> None` | 在 scope 下索引新文档；id 已存在时报冲突 |
| `update` | `(scope, docs: list[Document]) -> None` | 重建已有文档的索引；id 不存在时报缺失 |
| `delete` | `(scope, ids: list[str]) -> None` | 在 scope 内按 id 删除文档（幂等） |
| `get` | `(scope, ids: list[str]) -> list[Document]` | 在 scope 内按 id 点查文档；缺失的 id 从结果中省略 |
| `search` | `(scope, query: TextQuery) -> list[ScoredID]` | 在 scope 内做关键词检索（BM25 等），按相关性返回 top-k |
| `recall` | `(scope, query: TextQuery, output_fields: list[str]\|None=None) -> list[ScoredHit]` | 可选：同次请求按需回带完整 metadata；基类默认抛 `NotImplementedError`，调用方仅对此回退 search + get |

`recall` 与 `search` 使用相同的 Scope、FilterExpr、extensions、top-k 与高分优先语义。
`output_fields` 当前仅认 `"metadata"`；请求时回带记录的完整字典（含 `unit_id`、`entities`
及自定义键），不得只投影部分键；`None`/`[]` 不回带，metadata 为 `{}`。未知字段忽略并
记日志。原 `search` 返回 ScoredID、`get` 返回完整 Document 的契约不变。
通过 manager 暴露端口调用 `recall` 必须先按 `StorageAction.SEARCH` 授权，不绕过代理。

MySQL / MariaDB 全文预建表须使用 InnoDB、五维 Scope 与记录 id 的完整主键、
带单列 FULLTEXT 索引的 `tokens_text`（MEDIUMTEXT 或 LONGTEXT NOT NULL）及合法 JSON
约束。正文列 `text` 必须为 `LONGTEXT NOT NULL`，正文和词列均须使用 `utf8mb4`。
主键列的排序规则须与对应方言的 DDL 一致。MariaDB 的 `metadata` 列还须使用 `utf8mb4`。
配置的补齐词长须在 InnoDB 最小与最大词长之间（含两端）。数据库按相关度截断候选后才做应用侧重排，
因此保证候选集内的顺序。

### VectorStore（`vector.py`）

向量存储，统一 CRUD + ANN 检索。

| 方法 | 签名 | 语义 |
|------|------|------|
| `insert` | `(scope, records: list[VectorRecord]) -> None` | 在 scope 下新建向量行；id 已存在时报冲突 |
| `update` | `(scope, records: list[VectorRecord]) -> None` | 替换已有向量行；id 不存在时报缺失 |
| `upsert` | `(scope, records: list[VectorRecord]) -> None` | **可选能力**：在 scope 内按 id 幂等覆盖写入（有则替换、无则新建）；基类默认抛 `NotImplementedError`，调用方仅捕获此异常回退 `insert`/`update`，授权拒绝与真实后端错误原样传播。经 manager 代理调用须同时通过 `StorageAction.ADD` 与 `StorageAction.UPDATE` 授权；原 `insert`/`update` 契约不变 |
| `delete` | `(scope, ids: list[str]) -> None` | 在 scope 内按 id 删除向量行（幂等） |
| `get` | `(scope, ids: list[str]) -> list[VectorRecord]` | 在 scope 内按 id 点查向量行；缺失的 id 从结果中省略 |
| `search` | `(scope, query: VectorQuery) -> list[ScoredID]` | 在 scope 内做 ANN 近邻检索，按相似度返回 top-k |
| `recall` | `(scope, query: VectorQuery, output_fields: list[str]\|None=None) -> list[ScoredHit]` | 在 scope 内做 ANN 近邻检索，并按需在同一次请求内回带命中行 payload（当前仅认 `metadata`）；**可选能力**，基类默认抛 `NotImplementedError`，子类按需 override；未实现时调用方回退 `search + get` |
| `similarity_metric` | `() -> str \| None` | 返回 `search` 分数的标准化小写相似度度量名（`"cosine"` / `"ip"` / `None`，供去重内存同批 peer 复核判断）；基类默认返回 `None`，具体后端须在 `vector_impl/` 中显式覆写；经 manager 代理视为只读元信息，不触发 `ADMIN` 授权 |

原生多向量批量检索不扩入 `VectorStore` 基类方法表，而是作为 F09 `StoreCapability.BATCH_SEARCH` 可选能力与 `BatchSearchableVectorStore(Protocol)`（`search_batch(scope, queries: list[VectorQuery]) -> list[list[ScoredID]]`）维护：仅具备原生多向量批查的后端（如 Milvus）及全分片/全预装实例支持的透传包装层声明该能力并实现 `search_batch`（`RoutingVectorStore` 按全部预装实例交集在构造期固定能力集合，遵循 S09 §6）；调用方按 `StoreCapability.BATCH_SEARCH in capabilities_of(store)` 判断并经 `resolve_search_batch(store)` 解析（兼容动态代理与 Python 3.12+），不支持时回落逐条 `search`。经 `CompositeStoreManager` 授权代理包装时，声明 `BATCH_SEARCH` 的向量端口通过 `_AuthorizedBatchVectorStoreProxy` 静态暴露 `search_batch()`（兼容 `inspect.getattr_static` / `Protocol` 判定）并按 `StorageAction.SEARCH` 授权，`capabilities()` 免鉴权；结果条数与请求不匹配时须抛 `BackendError`。

### GraphStore（`graph.py`）

属性图存储，节点与边统一 CRUD + 邻域遍历。

| 方法 | 签名 | 语义 |
|------|------|------|
| `seed_ids` | `(scope, tokens: set[str], *, extensions=None) -> list[str]` | 在 scope 内按关键词/词项定位种子节点 id；`extensions["shards"]` 供共享图在截断前过滤，调用方不分片时不传该参数（兼容旧签名插件） |
| `insert` | `(scope, nodes=None, edges=None) -> None` | 在 scope 下新建节点/边；id 已存在时报冲突 |
| `update` | `(scope, nodes=None, edges=None) -> None` | 更新已有节点/边；id 不存在时报缺失 |
| `delete` | `(scope, node_ids=None, edge_ids=None) -> None` | 在 scope 内按 id 删除节点（连带其关联边）/ 边（幂等） |
| `get` | `(scope, node_ids: list[str]) -> list[Node]` | 在 scope 内按 id 点查节点；缺失的 id 从结果中省略 |
| `search` | `(scope, query: GraphQuery) -> list[Node]` | 在 scope 内从 query.start_id 出发扩展邻域/子图（多跳遍历） |
| `incident_edges` | `(scope, node_id, *, limit=100) -> list[Edge]` | 返回保留 source/target 方向的有界入出边；`supports_incident_edges` 为真 |
| `project_edge` | `(scope, edge, *, revision, nodes=None) -> None` | 按修订条件投影（见「接续管理与证据图能力」）；`supports_conditional_projection` 为真 |
| `unproject_edge` | `(scope, edge_id, *, revision) -> None` | 按修订条件撤投影；`supports_conditional_projection` 为真 |

GraphStore 只承载 `ASSOCIATE` 等路径产生的语义关联、共指、因果或引用关系。父子包含
关系的读取与遍历以 KV 中 `MemoryUnit.hierarchy` 为准，不通过 GraphStore 搜索或修复。

### FusionStore（`fusion.py`）

向量·倒排·正排融合存储。

| 方法 | 签名 | 语义 |
|------|------|------|
| `insert` | `(scope, records: list[FusionRecord]) -> None` | 在 scope 下新建融合行（向量/文本/标量/正排值一次写入）；id 已存在时报冲突 |
| `update` | `(scope, records: list[FusionRecord]) -> None` | 替换已有融合行；id 不存在时报缺失 |
| `delete` | `(scope, ids: list[str]) -> None` | 在 scope 内按 id 删除融合行（幂等） |
| `get` | `(scope, ids: list[str]) -> list[FusionRecord]` | 在 scope 内正排点查：按 id 读取完整融合行；缺失的 id 从结果中省略 |
| `search` | `(scope, query: FusionQuery) -> list[ScoredID]` | 在 scope 内做融合检索：向量 ANN 受 scalar_filters 约束，可选与文本相关性按 vector_weight 混合，返回 top-k |

### FSStore（`fs.py`）

本地文件系统存储（原始负载/二进制资产）。

| 方法 | 签名 | 语义 |
|------|------|------|
| `insert` | `(scope, key, data: BinaryIO) -> str` | 在 scope 下的 key 写入新文件，返回规范引用 ref；已存在时报冲突 |
| `update` | `(scope, ref, data: BinaryIO) -> str` | 覆写 scope 下 ref 处的文件，返回（可能更新的）ref；不存在时报缺失 |
| `delete` | `(scope, ref) -> None` | 删除 scope 下 ref 处的文件（幂等） |
| `get` | `(scope, ref) -> BinaryIO` | 打开 scope 下 ref 处的文件用于读取，由调用方负责关闭 |
| `stat` | `(scope, ref) -> FileStat` | 返回 scope 下 ref 处文件的元信息 |
| `object_id` | `(scope, key_or_ref, *, for_insert=False) -> str` | 可选能力；返回稳定对象标识，默认抛 UnsupportedCapabilityError；insert key、返回 ref、别名及 update 均须指向同一标识 |

#### 加密 FS 装饰器契约（PR1-1）

`encrypted` FS target 属于 PR1-1；inner 必须提供 object_id 能力，不能假定其返回 key。
未提供该能力时 encrypted 装配拒绝，raw 后端不受影响。update 可以返回新引用字符串，
但 object_id 必须保持不变，违反时抛 BackendError。LocalFS 规范化别名，InMemoryFS
将 insert key 转为规范 fs:// 引用；AAD 格式版本为 1，绑定完整 Scope、稳定对象标识与 fs_object 用途。

`encrypted` FS target 包装任意 inner FSStore，写入时整体加密文件内容，读取时有界读完整
密文后整体解密；`delete` 与 `stat` 委托 inner。`ref` 与 Scope 保持可寻址的明文，
完整 Scope 与 ref 所指的稳定对象标识必须进入 AAD。`FileStat.size` 表示 inner 中的密文长度，
不承诺等于明文长度。

装配参数：

| 参数 | 语义 |
|------|------|
| `inner` | 必填，指向被装饰的 FSStore 具名实例或内联配置；不得指向当前实例自身 |
| `cryptography` | 必填，指向 CryptographyProvider 具名实例或内联配置 |
| `max_plaintext_bytes` | 默认 64 MiB，单文件明文硬上限，必须大于等于 1；bool/浮点数非法 |
| `max_ciphertext_bytes` | 默认 0，密文读写上限；`0` 表示明文上限加 4 KiB 安全余量，负数/bool/浮点数非法 |

大小检查必须同时覆盖：写入时循环有界读取明文、落盘前检查生成密文、读取前按 `stat` 快速早拒、真正读取时
循环有界读取密文，以及解密后再次校验明文。`stat` 不能作为唯一边界，因为它与随后
`get` 之间存在 TOCTOU 窗口。

#### 全后端静态加密装配

标准 API/StoreManager 装配以 globals.storage_encryption_enabled 为统一开关，默认 false。
开启后全部具名 KV/FS（含注入 KV 与 public raw 端口）统一保护，并更新 Producer 共享缓存；
既有显式 encrypted 不双包，同 raw 端口沿用其既有 provider。关闭时不拆除显式 encrypted。
应用字节加密仍保留 key/Scope/路径等寻址元数据；完整落盘文件的保护由加密卷/后端承担。

全文、向量、图、融合、实体、Markdown 与文件型影子索引/audit/permission SQLite
的静态加密采用部署卷/后端。
启用时逐具名实例核查 params.at_rest 声明与位置绑定，契约见 S08 和 common/F04。内存后端及
SQLite :memory: 无落盘要求，但仍必须固定连接位置，拒绝初始覆盖及运行时切盘（S08）；
声明是运营方核查责任，不能冒充应用验证了远端磁盘。
StoreSecurity.enabled() 仍表达 Store 内部保护，索引的外部保护通过部署声明与宿主检查表达。
查询接口、BM25/ANN/原生过滤不变；本 PR 不新增密态检索或应用层全量解密检索路径。

Linux 管理加密卷须为完整块设备路径受 dm-crypt 保护的 ext4，具有 has_journal 特性及
可核查的非零内部 journal inode；非 ext4、无 journal、外部或无法核查的 journal 均拒绝。
初始化只接受新建镜像，须显式选择 ext4 与 journal，并在报告成功前核查实际文件系统
类型及内部 journal。格式化命令返回成功不能替代产物核查；失败须关闭已打开的临时
mapper、保留镜像供排查，不自动覆盖或修复已有卷。挂载后仍独立验证同一契约。

`StoreSecurity.encryption_binding` 是公开的可选装饰依赖契约，返回
`StoreEncryptionBinding(inner, provider, format)`；原生保护实现可返回 None。
绑定须指向实际原始 Store、实际 CryptographyProvider 及非空的兼容格式标识。
同 raw 的 provider/format 冲突必须拒绝；自动保护不得依赖具体装饰器类或私有字段。
自动包装由对应 Producer 选择配置的 target，显式注入原始具名引用与共享 cryptography；
返回保护对象必须声明相同依赖并通过健康检查。已保护的显式端口及 raw 别名复用现有对象。

`StoreManager.encryption_inventory() -> dict[StorageCapability, dict[str, object]]`
返回所有数据面实际使用的完整端口快照，capability 与 `capabilities()` 一致；每个对象须与
对应公开端口方法返回的对象一致，且不得隐藏领域数据面使用的可写 raw。统一开关开启时，
`StoreManagerProducer.resolve` 在公共边界验证全部 manager 插件的清单：配置的 KV/FS
具名端口不得遗漏，其保护须启用且健康；额外未配置的索引端口须声明内部保护。
配置的索引端口必须实际对应同名配置及插件声明的持久化位置，不得冒用内存配置。
缺失或不完整的保护能力抛 ValidationError，关闭开关时不要求旧插件实现该可选契约。

### EntityStore（`entity_store.py`）

实体反向索引（实体 → 关联的 memory）。F07 起是 `StorageCapability` 第七席 ENTITY，经
`manager.entity(name)` 取用，与其他能力同构。

| 方法 | 签名 | 语义 |
|------|------|------|
| `ensure_index` | `() -> None` | 确保索引已创建并就绪；实现可懒触发（首次读写时） |
| `find_by_entity_text_hash` | `(scope, entity_text_hashes, *, filters, shards=None, limit=500) -> list[EntityRecord]` | 按 `entity_text_hash` keyword term 精确查询（不做向量归并）；`shards` 非空时只返回选中分片的关联，空记录不返回 |
| `find_by_linked_memory_id` | `(scope, memory_id, *, filters, shards=None) -> list[EntityRecord]` | 反查：哪些实体关联了该 memory（unlink 用） |
| `execute_operations` | `(scope, operations) -> EntityBatchResult` | bulk 变更（INSERT/LINK/UNLINK/DELETE_IF_EMPTY/DELETE，UNLINK_UPDATE 仅兼容） |
| `search` | `(scope, query_vector, *, top_k, filters, shards=None) -> list[EntitySearchResult]` | 实体向量 kNN 检索；`shards` 非空时作为前置过滤 |

**LINK 的 `record` 是可选的**：带 `record` 时，目标文档缺失则用它创建（upsert）；不带时只对
已存在的文档增量追加，文档缺失则该条失败。分片包装层在 `split` 模式下保持同一语义——首次关联
到某个分片（该分片还没有这个实体的物理文档）且不带 `record` 时该条失败，已有物理文档时照常追加。
`UNLINK` 只增量移除、从不删除记录；`DELETE_IF_EMPTY` 在存储内原子判空并删除。

**隔离模型**：第一入参是 `scope: Scope`（契约 v2 起与其它 Store 对齐）；后端内部用
`space_id_from_scope(scope)`（`scope.space` → `scope.org` → 字面量 `"default"` 三级降级）
计算 routing；额外的隔离维度由 `EntityStoreFilters` 中非空的 `actor_id` / `assistant_id` /
`session_id` 分别生成 term。`from_scope` 将 user / agent / session 映射到这三项；空值
不生成该维过滤。后端按显式 filters 决定范围，不承诺同 user 下必然跨 agent/session 共享。
隔离仍由存储层强制（不变量 1）；授权按真实 Scope 判定（不变量 26）。

**partial failure 语义**：`execute_operations` 是 per-item 粒度——一条失败不影响其他，
失败 id 经 `EntityBatchResult.failed_ids` 回传，**不抛异常**（与主链路 `BulkWriteError`
的 all-or-nothing 相反）。`EntityStore.supports_semantic_search`（默认 `True`）声明后端是否
支持向量 kNN 语义检索，hash-only 后端（如 `ElasticsearchEntityStore`）覆写为 `False`，
使调用方跳过冗余 embedding 计算并兼容动态路由切换。分片包装层采用全部分片的全局交集
（`all(...)`），并在声明为 `False` 时于 `search()` 入口统一抛出 `UnsupportedCapabilityError`
（即使 `shards` 收窄到单个支持向量的物理分片也不局部放行，遵守 S09 §6 能力声明与执行一致）。

**显式候选 ID 过滤**：文档全文与向量召回接受 `unit_id`（或 `id`）条件时，
须在结果数量截取前应用候选范围及可下推的系统、Scope 条件。向量不能只先取全库
近邻再过滤候选 ID，否则高分无关记录可能占满候选窗口。SQLite 先按 ID 和其他可下推
条件筛选候选，再对候选计算距离。参数超过当前连接的上限时返回明确错误。普通无候选
ID 限制的向量召回路径保持不变。

**装配期降级**：entity 是增强层，builder 在必填连接参数（`hosts`）未配时返回 `None` 而
非抛错 → 无 ENTITY 能力 → 两侧消费方跳过（不变量 24 的端口表 None 过滤、不变量 31）。
这是可选增强层的降级策略；其他连接型后端缺必填参数时通常由 `require_param` 拒绝构建。

### MarkdownStore / DocumentShadowIndex（文档记忆真源，F08）

个人文档的授权日志导入以 `t_message` 的来源日计算 `daily_memory/YYYY-MM-DD.md`。
缺少合法来源日期时使用当前写入日，不补造消息时间。`t_event` 独立表述正文中的事件。
其他写入维持既有选日规则。Markdown 路径、影子索引的类别和文件指针取自同一单元。

文件读改的 basename、project、team 必须是单个路径分量；最终路径仍检查根目录边界。
领域编辑在共享写锁内、写 Markdown 前复核受影响块的影子记录。有效及归档记录必须全部
处于目标 Scope 或 API 显式授权的共享画像集合内；无法确认归属、同正文有未授权副本时
拒绝修改，不将此情形降级成当前 Scope 下的新记忆。标题及会改变块边界的编辑同样复核。
底层 Markdown 端口负责文件和路径操作，块级归属由同时持有影子索引的领域存储强制执行。

文档模式（`globals.write_document=true`）的真源形态：`MarkdownStore` 是人类可读 markdown
视图，`DocumentShadowIndex` 保存机器可读条目。领域 `list` 只从 shadow 读取，再执行
过滤、计数、排序和分页；同时装配的 KV 端口不会扩大文档列表的数据源。该语义与文档
`get/update/delete` 保持一致，不隐式承诺 Markdown/shadow 与 KV 的混合记忆读写。

Markdown 文件包括 `USER.md` / `MEMORY.md` / `daily_memory/日期.md`，按
`memory_class` + `project` 分流落盘。`DocumentShadowIndex` 是机器真源（单 sqlite 文件承载 `memory_unit` 全量 + `memory_fts` 倒排
+ `memory_vec` 向量三表同库，靠隐式 rowid 关联）。二者为 F08 新增的第八、第九 capability
（MARKDOWN / DOCUMENT_SHADOW）。复合 StoreManager 按配置声明装配端口，经
`manager.markdown(name)` / `manager.shadow_index(name)` 取用，与其余七类同构暴露。
`StorageCapability.namespace` / `port_method` 公开能力对应的
配置命名空间与端口方法，其中 DOCUMENT_SHADOW 对应 shadow_index（非 document_shadow_store）。
统一静态加密启用时，Markdown root 与影子 SQLite db_path 由插件声明并绑定部署保护；
两者要求显式位置，SQLite :memory: 仅免部署证明，位置仍固定，详见 common/F04。

两端口是文档记忆的双写对——`CompositeDomainStore.add/update/delete` 文档分支同步写 md 块 +
shadow 索引；同进程的写入、`edit_md_file` 及完整对账须在读取旧状态前，按固定顺序获取
根目录与影子索引的共享资源锁，保持到成功或补偿结束。共享任一资源串行，两者独立可并行。
写窗口按资源计数；等待锁期间关闭的看门狗不得继续访问依赖。跨进程与外部编辑器不在保证范围。
`DocumentShadowIndex.write_lock_key: str` 是进程内协调标识：默认按实例，跨实例共享后端
必须返回相同稳定标识；SQLite 按实际数据库的归一绝对路径（含符号链接解析），`:memory:`
按连接实例区分。标识不包含 Scope，不改变授权或查询过滤；存储位置不在单次操作中途切换。
获取整组资源锁的等待有界，超过上限抛后端错误，并释放已取得的锁。
普通归档保留 Markdown 正文供历史回溯。Dreaming 去重归档时移除可准确定位的冗余 Markdown 块，影子索引保留归档条目。文件同步只删除有效记录；纠正历史、遗忘和归档记录保留，其正文不会因同步重新生效。既有归档记录不会触发批量文件重写。
写失败沿用既有尽力补偿语义，不保证补偿本身一定成功。完整算子
契约见 F08-document-memory.md（§2 MarkdownStore / §3 影子索引 / §4 写入路径分流 / 决策四写失败
补偿）。**scope 原生隔离**：影子索引 `memory_unit` 表加 org/space/user/agent/session 五列
（对齐 KV 五段等值 WHERE），与 project+category 列隔离正交——project 是收窄维
（`IN ['', value]`），scope 是身份隔离维。`list_units_by_md`（看门狗跨 scope
诊断）/`delete_units`（幂等按 unit_id）例外不限 scope。

普通文件对账在删除前用 `latest_scope_by_md` 跨范围查询该文件最近插入且 org 非空的
Scope，无有效历史返回 None。可唯一定位的一对一替换优先继承原条目。当最终 Scope 缺少
org、文件从对账失败中恢复，或有无主正文消失时，所有未知新增正文只登记为无主块。
若同一正文既有 active 记录又有无主记录，磁盘份数不足 active 条数加一时也按此处理。
正文完全消失时删除全部匹配的 active 条目。已知历史和无主正文都不自动补登。

无主块只按相对路径（以 `/` 分隔）和正文 hash 持久化，不参与列表、召回或写入去重。
Windows 上，`list_units_by_md`、`latest_scope_by_md` 和 `document_units` 按与无主块
相同的规则匹配路径，忽略大小写和分隔符差异。生命周期过滤和最新归属选择覆盖同一文件的
全部拼写。POSIX 上记忆条目仍按原路径精确查询。路径匹配不改写存储的文件名或项目名。
Windows 普通文档按大小写不敏感的文件名和固定目录名识别类别，项目名保留原拼写。
单块替换优先读取原条目的项目名，其他补登使用 `latest_project_by_md(scope, md_filename)`
查询同文件、同一完整五段 Scope 最近写入的项目名。无记录或后端未实现时返回空串。
仅当项目名与路径推断值按平台规则等价时才沿用已存拼写，项目过滤仍精确匹配。

`unowned_hashes_by_md(scope, md_filename)` 跨范围返回无主 hash 集合，
`update_unowned_hashes_by_md(scope, md_filename, *, add, remove)` 原子增删该集合。
显式写入相同正文保留隔离记录，直至文件中该正文完全消失。`list_md_filenames` 同时
枚举有记忆或无主块的文件。同一文件只返回一次，优先保留记忆条目中的路径拼写。
启动时在文档锁内调用 `quarantine_empty_watchdog_units()`，
将确认属于旧看门狗的空归属普通 active 行转为无主块，同一事务分批删除原行及关联投影，
返回移除条数。无法解码或已有受保护快照的记录不迁移。只更新隔离记录不计入同步文件数。

`DocumentShadowIndex.supports_unowned_blocks` 默认关闭。启用 LocalWatchdog 必须在构造时
确认该能力。后端须完整实现上述隔离查询、更新、文件枚举和迁移，以及下述故障恢复接口。
未声明支持时，隔离及恢复方法抛出 `UnsupportedStorageCapabilityError`。
声明支持却遗漏实现时，基类抛出 `NotImplementedError`，避免把缺失能力当作空结果。

`pending_watchdog_paths()` 读取未完成对账的路径键，`set_pending_watchdog_paths(paths)`
在文档锁内原子替换该集合。根路径 `.` 表示迁移或枚举失败，暂停事件同步且
`health()` 抛出 `HealthCheckError`，下次完整对账保守处理所有现存文件。
单文件失败只影响对应路径，其他文件继续对账。未核验文件不能触发隐私自动接管。
恢复成功后清除相应记录。无法保存失败范围时，启动失败并释放监听器。
实时事件与停机巡检共用路径键，删除事件在文档锁内复核磁盘，文件已存在时按现有内容同步。

**召回与物化作用域口径**：`search_fulltext` /
`search_vector` 与检索物化回读（`DomainStore.get_for_recall` → `get_units(..., relax_session=True)`）
默认对 `org`/`space`/`user`/`agent` 四段严格等值（仅放宽 `session`），**仅当入参为非空 `space` 且完整 `KERNEL_COORD_KEYS`（`user`/`agent`/`session`）全空的纯空间 Scope**时按硬分区维（`org`/`space`）放宽主体维，防空主体维或仅 `session` 越权；普通向量召回保持 vec0 四倍过采样后过滤预算契约（不回落全表扫描，`ShadowRecaller` 全文路提供前置过滤互补），写入去重（`ShadowDedup`）要求实现声明 `supports_strict_scope=True` 并传 `strict_scope=True` 强制按完整五维前置预过滤；`DomainStore.get` / `get_units(..., relax_session=False)` /
`find_unit_ids_by_content_hash` / `list_units` 仍五段严格等值（点查/列表不放宽）——召回与点查/列表口径
不一致是有意为之的已知边界。

**向量降级**。缺少 embedder 或 sqlite-vec 时，shadow 仍提供全量和全文检索，
向量召回返回空列表。删除记忆和更新正文时仍要使历史向量失效。已有向量表但无法加载
扩展时，同事务登记待删 rowid，扩展恢复后在连接可用前原子清理旧向量和待删记录。
降级期间不生成新向量。文档模式仍要求装配 shadow，缺失时数据面抛出
`UnsupportedStorageCapabilityError`。

## 数据结构

### KV（`types.py`）

| 类型 | 关键字段 |
|------|----------|
| `KVMemoryListResult` | entries: list[tuple[str, bytes]] / count: int |

### 向量（`types.py`）

| 类型 | 关键字段 |
|------|----------|
| `VectorRecord` | id / vector: list[float] / metadata |
| `VectorQuery` | vector: list[float] / top_k / filters: FilterExpr \| None / extensions: dict[str, Any] |

层级索引 metadata 在既有 `unit_id`、`content_layer`、`tier`、`lifecycle`、`seq`
基础上增加：

| 键 | 表示 |
|---|---|
| `hierarchy_kind` | kind 的字符串值；空 hierarchy 时缺省 |
| `hierarchy_role` | role 的字符串值；空 hierarchy 时缺省 |
| `hierarchy_status` | 非空结构恒写 active/dismissed |
| `tree_parent_id` | 直接父 id；根或未挂接时为空串 |
| `tree_span_start` | UTC epoch 毫秒区间起点；未声明区间时缺省 |
| `tree_span_end` | UTC epoch 毫秒区间终点；未声明区间时缺省 |

三个 tree_ 字段是索引/过滤名；HierarchyRef 内部字段及序列化键仍为 parent_id/span_start/span_end。
这些通用名称不再属于树保留键，system_metadata 同名业务值继续接受；不提供旧树字段别名。
裸通用过滤键按原有规则归 user_metadata，显式 system_metadata 路径仍读取系统业务值。

同一 unit 的 L0/L1/L2 VectorRecord 必须携带相同的 hierarchy metadata；现有记录 id
格式保持不变。

### 全文（`types.py`）

| 类型 | 关键字段 |
|------|----------|
| `Document` | id / text / metadata |
| `TextQuery` | text / top_k / filters: FilterExpr \| None / extensions: dict[str, Any] |

Document 使用与 VectorRecord 相同的六个 hierarchy metadata 键，并保留既有
`content_layer`。L0/L1/L2 文档的当前 id 规则保持不变；增加 metadata 不改变主键。

### 层级过滤与区间表示

层级过滤继续使用现有 `FilterClause(field, op, value)`，不新增查询结构：

- kind/role/parent 精确过滤使用 `EQ`，例如
  `field="hierarchy_kind"`、`field="tree_parent_id"`。
- 区间相交 `[query_start, query_end]` 表示为
  `tree_span_start <= query_end AND tree_span_end >= query_start`，即分别使用 `LTE` 与 `GTE`。
- 树区间与普通 temporal 字段的时间投影统一写为 UTC epoch 毫秒，朴素 datetime 按 UTC
  解释；带时区值保留实际时刻，不使用服务器本地时区。真源保留原时间表示；
  没有区间时不落时间哨兵，普通字段的既有缺值与哨兵规则保持不变。
- filters 只承载 scope 之外的谓词，scope 仍是 Store 方法的显式第一参数。

后端若不能原生执行区间谓词，可以在同 scope 候选上做等价后过滤，但不得放宽结果语义。
裸结构字段只读 `HierarchyRef` 真源，用户同名 metadata 不覆盖它。索引更新先清旧结构投影，再生成当前值；Unified 写到 system_metadata 的结构副本不得被其他 builder 当成旧值再次索引。
索引重建必须枚举 KV 真源的 MemoryUnit，重新生成内容层与 hierarchy metadata；不得从
旧索引反推 hierarchy。

### 图（`types.py`）

| 类型 | 关键字段 |
|------|----------|
| `Node` | id / label / properties |
| `Edge` | id / source / target / relation / properties |
| `GraphQuery` | start_id / relation / depth / limit / extensions: dict[str, Any] |

### 融合（`types.py`）

| 类型 | 关键字段 |
|------|----------|
| `FusionRecord` | id / vector / text / scalars / value: bytes |
| `FusionQuery` | vector / text / scalar_filters: FilterExpr \| None / top_k / vector_weight / extensions: dict[str, Any] |

### 文件系统（`types.py`）

| 类型 | 关键字段 |
|------|----------|
| `FileStat` | ref / size / content_type / created_at / updated_at |

### 通用（`types.py`）

| 类型 | 关键字段 |
|------|----------|
| `ScoredID` | id / score / metadata（可选） |
| `ScoredHit` | id / score / metadata |

**注**：所有 `metadata` / `filters` / `scalar_filters` 只承载 scope 之外的额外谓词，scope 作为显式第一入参，不混进这些结构体。

## 文档后台组件生命周期

当 StoreManager 提供默认影子索引端口且 `globals.watch_document` 开启时，装配根解析
看门狗。默认看门狗依赖默认 Markdown 端口提供非空监听目录。端口缺失或解析后的目录为空
或仅包含空白字符时，抛出 `ValidationError`。
`globals.write_document=true` 也要求默认 Markdown 端口。

Watchdog 不属于存储 capability，由装配根持有并显式启动。start 必须在事件循环
就绪后调用，且该循环须持续运行到 Watchdog 停止；stop 幂等地停止事件/任务准入、
取消定时器并等待已进入数据面的同步工作，
返回后不得再访问 shadow。此等待不得依赖调用方事件循环继续执行。
排队但尚未进入数据面的工作在停止后不得访问依赖，旧代工作不得因重新启动而复活。
装配根在 watcher、摄入和调度使用者停止后，按共享所有权去重关闭 shadow 等连接；
失败装配只回滚本次新建资源，不关闭借用对象。

## 实现注册机制

```
jiuwen_memory/storage/<store>_impl/
    __init__.py             # 重导出实现类
    <impl_class_snake>.py   # 具体实现 + 尾部 @XxxProducer.register("name")

jiuwen_memory/storage/store_manager_impl/   # 管理面实现（CompositeStoreManager）
jiuwen_memory/storage/domain_store_impl/    # 数据面实现（CompositeDomainStore + Recaller 全家）
```

各 Producer：`StoreManagerProducer` / `DomainStoreProducer` / `RecallerProducer` / `KvProducer` /
`FulltextProducer` / `VectorProducer` / `GraphProducer` / `FusionProducer` / `FsProducer` /
`EntityStoreProducer` / `MarkdownProducer` / `ShadowIndexProducer`；文档看门狗使用
`WatchdogProducer`。
注册由 `storage.bootstrap.register_backends` 统一触发。`DomainStoreProducer` 不是平级
YAML 入口——domain_store 由 manager 工厂内构建（manager 是唯一装配入口）。

具体 Store target 名与实现文件列表归 `jiuwen_memory/storage/AGENTS.md` 维护；本 spec 只固化
Store 抽象、跨后端不变量与注册机制。

## 与其它 spec 的关系

| 关联 spec | 关系 |
|-----------|------|
| S03-control | InMemoryEngine 继续使用 KVStore 读取；CloudEngine 的 MemoryUnit 真源读取经注入的 DomainStore（点读 `get` / 列表 `list` / 枚举 `scopes()`）；目标生命周期/治理操作按显式 Scope 定位，全局 sweep/offboarding 才跨 Scope 枚举 |
| S04-retrieval | Retriever 经 `StoreManagerProducer.resolve` 取全局 manager 并持其 `domain_store()`，不持有召回路；`Recaller` 契约与实现归本层数据面，由 `for_manager` 按 `domain_stores.<name>` 的选择键在构建期同步组装（具名构建用 `config.name` 预注册、匿名构建用合成名预注册打破循环） |
| S05-construction | 构建层通过本层抽象做真源与索引持久化 |
| S07-common | 定义 `MemoryUnit.hierarchy`、`HierarchyKind`、`HierarchyRole` 与 `FilterClause` |
| S08-config | Store 连接参数与 `*.active` 可由 ConfigSource 晚绑定；切换后端不包含数据迁移 |
| architecture.md §5 | 可配置真源形态（文档/结构化）与多后端 |


## 接续管理与证据图能力

`KVStore.persistent_atomic_records` 默认 false，表示固定持久命名空间和单记录原子替换，不代表 CAS。`claim_single_writer(namespace)` 默认不支持；支持者持有管理写者排他声明直到 close，第二写者必须失败，不能把单进程 RLock 当跨进程互斥。Registry 显式使用具名端口，测试 ephemeral 例外不得用于生产。

`GraphStore.supports_incident_edges` 默认 false；`incident_edges(scope, node_id, *, limit)` 返回保留 source/target/id/relation/properties 的有界入出边，不跨 Scope。角色图装配要求该能力；不能用无向邻居列表冒充有向关系。节点和边属于可重建投影，关系真源在 Registry KV 的关系头与修订记录；投影 ID 使用专用前缀，后端更新邻接后不得因旧邻接删除已移到其他端点的边。

**条件投影（可选能力，已实现 `kv` / `memory` / `neo4j`）**：`GraphStore.supports_conditional_projection` 默认 false；支持者提供 `project_edge(scope, edge, *, revision, nodes=None)` 与 `unproject_edge(scope, edge_id, *, revision)`。`project_edge` 在单个原子操作（事务或后端写锁）内按边 ID 读取当前边：不存在且无更高撤回墓碑则创建（节点按 ID 创建或复用、从不删除）；当前修订小于 `revision` 则原地更新端点与属性；相等且内容一致视为已完成、不做改动，相等但内容不同报 `ConflictError`；大于则拒绝并报告已有更新版本。`unproject_edge` 仅当当前边修订不大于 `revision` 时删除该边，不删除任何节点，并记录撤回墓碑使更旧修订的重放无法复活已被撤回的边。普通 `insert` 仍保持"重复 ID 报冲突"。关系投影器依赖此能力实现确认丢失后的安全重放，不能以"先删后插"代替。

### 派生构建与借用资源

`DomainStore.supports_exact_metadata_lookup` 默认 false；声明 true 必须保证系统元数据等值过滤查询从真源读取，写成功后立即可查，不能依赖异步索引。`KVStore.release_single_writer(namespace)` 只释放该命名空间写者声明，不关闭数据库；默认不支持。使用方释放自己的 claim，资源所有者负责 close，借用 KV 的图实现不关闭 KV。

### 角色记忆的条件更新

派生 `updated` 推迟到后续版本（见 [construction/F11 第 12 节](../features/construction/F11-role-memory.md#12-已知遗留与外部依赖)）。Registry 并发依赖单写者声明与 `expected_revision`；隐私 KV 包装保留后端的资源绑定和单写者声明。

Neo4j 的 ssl_verify=true 要求 bolt+s:// 或 neo4j+s:// 及 ssl_ca_cert，动态 URI 重绑定不得绕过校验。自定义 CA 通过驱动显式 encrypted=True 与 trusted_certificates 传递（驱动侧 URI 转为对应无后缀 scheme，仅作为加密参数表达方式，连接仍强制 TLS）。健康检查不得执行建约束 DDL，首次写入前须完成所需唯一约束。

### Registry 跨平台排他写者

SQLite 的固定 Registry 路径通过独立锁文件排他：POSIX 非阻塞 flock，Windows
非阻塞 msvcrt 字节锁。重复写者立即报 ConflictError，句柄由 release/close 释放。
同进程的 Adapter 可共享一个持锁 runtime，不通过创建第二个写者实现接续。

### 内存检索索引并发快照

内存向量、全文端口允许查询与索引修改交叉执行。每次查询从一致的索引快照计算，
修改不能使查询迭代失效；全文文档与对应分词数据取自同一快照。评分与排序不占用
索引写锁。输入记录及 get 返回值与内部记录隔离，更新替换记录而不修改已有快照。
该保证限定于单个索引，不提供正文、多个索引与 Registry 之间的事务快照。

## 敏感片段与脱敏真源

隐私能力经独立的 `PrivacyStore` 维护私有状态，复用 BaseStore、Producer、StoreSecurity
和加密装饰器契约；不注册为 StoreManager 普通端口，不由普通 KV、DomainStore 或
召回接口返回原文。片段值与引用清单主体加密；用于定位的 Scope、对象 ID、等级及修订
标识属于控制元数据，不应被描述为整个私有数据库均已加密。部署须保护状态路径和备份。

### 私有 Store 契约

`PrivacyStoreProducer.TOP_NAME = "privacy_store"`；依赖由隐私配置显式选择。
受保护 Store 必须声明有效 StoreSecurity；业务保护层不直接执行 SQL 或调用密码学。
加密包装层调用既有 CryptographyProvider，原始后端负责持久化与事务。

私有状态可以经适配层依赖独立 KVStore。适配层须将同一完整 Scope 的片段、当前
清单、引用及恢复候选作为一个有界状态，使用原生条件写原子发布；冲突抛 ConflictError，
不得覆盖其他发布者。嵌套事务失败回滚到保存点。该事务不扩展为跨业务真源的事务。
`supports_compare_and_swap` / `compare_and_swap` 提供此处需要的条件创建、替换和删除，
替换值不设 TTL。加密维护的 `compare_exchange` 仅更新或删除现有记录，保留绝对过期时间。
隐私保护端口不提供明文迁移能力，受保护记忆的写入仍经隐私真源边界。
私有 KV 及其递归 KV 依赖必须内联创建，不得引用普通具名 KV 端口，也不注册为普通
端口；连接参数在装配时固定，不跟随业务 KV 的 ConfigSource 热切换。后端切换不迁移
数据；旧专用私有库与 KV 状态格式须显式区分。

| 操作 | 契约 |
|---|---|
| `stage_fragment(scope, token, value, level)` | 对本次原值生成不透明受保护引用，不落盘；上层按 TTL/容量管理暂存 |
| `reference(scope, token)` | 点读不透明引用，不解密敏感值；来源绑定随合法路由保留 |
| `get_fragment(scope, token)` | 点读并透明解密敏感值，调用方须已完成二次认证及资源判权 |
| `get(scope, unit)` | 读取并认证当前关联清单；缺失抛 NotFoundError |
| `search(scope, units, *, revision=None)` | 按记录 ID 与可选修订号定位当前/恢复清单；不检索敏感原文 |
| `insert/update(scope, snapshot, fragments)` | 同一私有事务内保存清单、片段及引用；插入冲突/更新缺失分别报错 |
| `checkpoint/confirm/reconcile` | 保留旧引用、确认外部写入、按实际存续版本恢复；未知结果保留候选 |
| `delete(scope, units)` | 删除精确 Scope 内指定记录及恢复引用；units=None 清理该完整 Scope，返回被撤销的 token |
| `transaction(scope)` | 私有后端事务，可嵌套；不承诺与业务 Store 的全局原子性 |

数据方法显式接受完整 Scope；读取、检索和删除不得跨 Scope。维护枚举 `scopes()` 不
读取敏感值；上层处理前缀清理时先枚举匹配，再逐个按精确 Scope 删除。
清单读取可以用于正常处理中的关联认证，不能因此解密敏感片段。普通记忆读取仍走
原来的脱敏真源 Store；加密装饰器不能替代二次认证、当前资源判权及修订校验。

### 关联与密码学绑定

| 对象 | 绑定与约束 |
|---|---|
| 脱敏占位符 | `[JW-PRIVATE:<48 位小写十六进制随机标识>]`，不编码原值，不构成访问凭据 |
| 敏感片段 | AEAD 绑定来源完整 Scope、token、等级、用途 `privacy-fragment`；加密上下文版本为 1 |
| 引用清单 | AEAD 绑定目标完整 Scope、`<memory/message>/<unit_id>:<revision>`、用途 `privacy-manifest`；主体包含 token 集合、指纹、段位置及仅限制原文交付的 `credentials` 片段集合 |
| 修订标识 | `privacy_revision` 与 `privacy_message_revision` 分别服务正式记忆和原始消息，由服务端生成 |
| 内容指纹 | 覆盖段正文、L0/L1、标签、实体、用户元数据及事实文本；不含索引构建追加的技术性 system_metadata |

非保留系统文本元数据仍需保护，其 token 纳入认证清单。相同指纹和 token 集合可以复用
已认证修订号；未知、过期、无来源或损坏的引用拒绝写入。正常构建可认证仅含引用的清单，
不能解密敏感片段。合法同组织路由保留片段的来源加密绑定，并密封目标清单。
privacy_rule_ids / privacy_categories 只保存有限分类依据，不包含原值，且不参与
保护正文指纹；它们不能替代关联和授权检查。修订号表示记忆/消息保护快照，不是独立的规则版本；当前不持久化策略版本历史，配置变更
通过重建运行时及既有内容校验生效。

### 提交、失败和清理

正文、索引及直接 `/memory/`、`/messages/` 写入前均保护。
原文消息写入保护反序列化副本，不修改当前抽取输入；持久化历史读取保持脱敏，不自动
解密。普通正文及派生索引在索引构建入口统一保护，向量索引从脱敏内容生成。嵌套加密 KV 只在同一次
精确 Scope/key 操作内跳过重复编码，不豁免其他键；StoreSecurity 能力保持透传。
私有关联的提交和回收由 KV 真源边界维护；索引包装层只复检投影并同步已提交修订号。
委托写入前持久保留旧清单与片段的密文恢复引用。插入冲突或其他写入异常时回读真源：
旧值仍在则恢复旧关联，新值已写则保留新关联，确认不存在才清理。回读失败时保留候选
快照及引用；下一次成功写入或硬删再回收，不将其开放为普通历史查询。
实例内写入和删除共享互斥边界；各后端不共享全局事务。缺失、版本不符或无法认证的
关联仍拒绝还原，业务真源中可留下的内容必须是脱敏表示。
多个 Runtime 共用后端时，同一 Scope 的业务写入须串行路由；私有状态条件写不构成
整个业务提交协议的分布式锁。

原始消息和正式记忆分通道计引用。显式硬删、回滚删除及空间删除撤销相应关联，最后
一个引用消失后清理片段。先完成真源删除再回收对应私有状态，删除异常保留未确认的引用；
仅删除检索投影不回收私有状态。来源删除不自动推断为删除全部派生记忆；软删状态不允许人的
原文展示，分级自动硬删仍是 TODO。指纹和清单校验不替代查看时的正常资源判权。
清理针对逻辑记录和引用，不声明备份、数据库日志或存储介质已经完成可验证擦除。

隐私文档模式需要声明保护能力的 Markdown 和 shadow 端口。SQLite 的受保护快照保存
Markdown 文本和按块顺序排列的现行单位 ID。Scope 仍由影子条目判定。个人与团队
文本的写入和编辑在发布前生成完整策略处理后的快照，编辑要求保留块数量及标题、单行正文的
存储结构。`CompositeDomainStore.add` 在隐私文档模式下要求文本块（含代码）与经验、
视频等专用记录分批提交。混合批次在准备私有状态、写文件或更新索引前抛出 `ValidationError`，
与输入顺序和目标文件是否相同无关。批量新增文本先准备所有块的私有状态，再一起发布
Markdown 和 shadow。文件替换
使用临时文件和原子重命名。发布中任一文件失败时，shadow 事务
回滚，已替换且未被再次修改的文件按旧快照恢复。现行 ID、已取代版本及其索引在同一
shadow 事务内提交。加密片段使用既有清单检查点和真源回读恢复，跨后端及崩溃不提供
全局事务。文件不匹配时拒绝文档读取及追加或编辑，并保留已提交的 shadow 条目供检索。
受保护和普通文档可共用根目录。监听在受保护文件同步前核对已提交块标识，先脱敏后发布文件及索引。
外部首次编辑旧文件时，只有索引能确认单一用户、单一活动文本块且无混合归属，才能按
既有范围升级为可还原文档。无法确认归属的外部内容只生成不可逆脱敏预览。
通过 API 转换旧文本文件时，先匹配旧文件中的块与索引，再按原 ID、Scope 和版本关系更新；
无法唯一匹配时拒绝转换。受保护更新、巩固及删除同时维护快照和索引，
硬删除的私有引用在真源确认后回收。

`publish_profile` 在写锁内执行 `verify_inputs`，从返回的已复核同 Scope 条目继承允许的引用。
画像游标、摘要来源头与正文分开处理，技能只创建新文件，视频和经验沿用独立文档格式。
原文精确检索及分级 TTL/cloud/share 执行未提供。
完整披露契约见 [S10](S10-security.md#隐私保护与用户访问控制)。

## 逻辑分片能力协议（第一阶段已实现）

本节是 F09 的契约。**第一阶段已落地**：`ShardResolver`（`rule_based`）、`ShardLocator`、
`ConditionalKV`（内存 / PostgreSQL / Redis / MySQL / MariaDB）、KV / 向量 / 全文 / 实体四类 `shard_routed`
包装层与关联图 `shard_routed` 包装层（证据图不分片）、`DomainStore.get_in_shards`、拓扑登记与对账、
`--relocate-shard` 数据搬迁与归属存储的 `encrypted` 条件 KV 转发、`resource_descriptor()` 与启动期自动拓扑登记。
实现按 S09 注册与装配；决策与失败恢复流程见 [F09](../features/storage/F09-logical-sharding.md)。

实现映射：Store 级能力由 `storage/capability.py` 的 `StoreCapability` 声明（`BaseStore.capabilities()`），
而不是本节早期草案里的独立能力对象；能力集装配期固定。`SHARD_ROUTED` 标识分片路由包装层，
装配器据此判定是否处于分片部署（不再从某个内层的 `SHARD_PREFILTER` 推断）；声明该能力即承诺实现
`storage/shard_port.py` 的 `ShardRoutedPort` 协议（`shards` / `locator_name` / `shard_descriptors`），
需要外部定位端口的实现同时实现 `ShardLocatorConsumer`（`bind_shard_locator`），持有归属台账与拓扑
登记的实现额外声明 `SHARD_PLACEMENT`（`ShardPlacementOwner`：`register_topology` / `read_topology`）。
装配器只按能力取端口、按协议访问，不 `getattr` 探测方法。`ConditionalKV` 是 `KVStore` 之外的
独立 ABC（`storage/kv.py`），归属存储必须同时实现 `KVStore` 与它；当前 PostgreSQL / Redis / MySQL / MariaDB /
内存实现声明该能力，SQLite 等单写者后端不得作归属存储（仅限单机测试）。

MySQL 和 MariaDB 的物理资源描述保留配置中的库名和表名，支持离线装配。
`lower_case_table_names=1/2` 的实例仅接受服务器的小写拼写，模式 0 允许大小写不同的独立表。
迁移先校验可能折叠的名称，全部端口通过身份预检后才允许修改数据。
MySQL 和 MariaDB KV 的 `mget` 只做五维精确读取；跨会话召回走 `mget_for_recall`，
先按 `scope_dims` 下推候选坐标，逐 owner 授权后按精确五维回读明文，不经 `scopes()` 全表枚举。
候选键按 1000 个分批发现 owner，各批次收齐后按五维坐标去重：同一个 owner 只授权一次、回读一次，
每个 `(Scope, key)` 在结果里只出现一次。
`mget_partial` 通过单次带 TTL 条件的 SELECT 返回命中子集，保留空字节串，省略过期和缺失键；
`mget_partial` 与 `read_many` 的 `IN` 列表按 1000 个键分批，参数个数不随调用方批量线性增长。
`read_many` 仍按物理行读取。数据库故障向上抛出。

MySQL 和 MariaDB KV 声明 `supports_atomic_batch`：`compare_and_swap_many` 在一个事务内按完整主键
排序逐行加锁并校验，任一项不匹配即整批回滚，全部匹配后才写入；`expected=None` 要求缺席或已过期，
过期行就地复活。会话在建连时钉 `READ COMMITTED`（与 PostgreSQL 同口径）：对不存在的行加锁不取
间隙锁。第一轮确认缺席的键写入时走纯 `INSERT`，并发插入由唯一键冲突兜底并返回 `False`；
不得改用 `ON DUPLICATE KEY UPDATE`——它对重复键不报错而是就地改写，两个写入者都会成功。
`scan_prefix` 用字面前缀匹配并带 `LIMIT`，不物化其余值。`supports_remaining_ttl` 为真。
`renew_leases` 先取一次存储端时钟，再把该时刻作为绑定参数传进判活与延长两条语句——两处共用同一
基准，不存在「SELECT 判活时还在、UPDATE 时已到期」却仍报 `RENEWED` 的窗口；已过期行不复活，
永久记录返回 `LOST`。带期限的事务按剩余预算收紧 `innodb_lock_wait_timeout`，退出后恢复原值；
复原失败的连接直接关闭，不带着收紧的会话变量回池。
`auxiliary_key_max_chars` 声明为 165（`ID_MAX_CHARS`），供上层按后端键宽生成辅助键。
`max_value_bytes` 声明为 `MAX_VALUE_BYTES`（16,777,215 字节，`MEDIUMBLOB` 上限），
写入前据此拒绝超限值；隐私存储按该声明在装配期校验 `max_state_bytes`。
`coordination_key` 复用 `migration_identity` 的不透明标识，`bind_coordination` 用 `ContextVar`
钉住装配时的 DSN，晚绑定换库期间不跟随 active 切换；DSN 的主机、端口或库名在运行期变化时
拒绝旧实例，只放行同位置的凭据轮换。

MySQL 和 MariaDB KV 的 `health()` 每次探测绑定表及必要列的读取权限。已建池的运行期探测
失败抛出 `HealthCheckError`。零行探针仅验证读取路径，初始化时单独检查表形状和主键。

MariaDB 向量沿用 pgvector 的命中接口，按有效 Scope 过滤，返回 ID、分数和按需选择的元数据。
`similarity_metric()` 对 COSINE 返回 `"cosine"`，对 L2 返回 `None`。

### 能力发现与代理

Store 提供稳定的能力描述和按能力标识取得的类型化端口；描述包含协议版本，缺失或版本不兼容返回 `UnsupportedStorageCapabilityError`。能力对象不单独拥有连接资源，归提供 Store 管理。授权与加密代理显式实现/转发能力，保持 Scope、安全和资源身份；禁止通过私有属性找回原始 Store。暂时故障为 BackendError，不改变能力集合。

加密代理**不得包装 `SHARD_ROUTED` 端口**：加密只作用于物理分片表 / `passthrough` / 归属存储（每分片独立密钥），
外层再包一次会双重加密并丢掉分片粒度，因此该组合在装配期（含显式 `encrypted` 配置）直接拒绝，
也不得靠方法名转发去"保持"分片能力。

归属存储的部署形态属于该能力的前提：Redis 后端使用单节点客户端，只支持单机 / 主从，**不支持
Redis Cluster**（需要 `redis.RedisCluster` 客户端与真实集群集成测试，当前未实现）。

Redis KV 以字节读写值。即使连接 URL 含 `decode_responses`，也按原始字节比较和返回，其他 URL 参数按驱动规则生效。

配置 Redis KV 的 `params.redis_lua` 为 `off` 时，条件写（含批量）、摄入续租及有界迁移读取使用 WATCH 事务，全程不发 EVAL、EVALSHA 或 SCRIPT 命令。默认 `on` 优先使用 Lua；只有服务端明确拒绝执行脚本命令时，该客户端才切换到事务路径。键权限不足、事务命令被拒、断连或提交结果不明均须对调用方报错。Lua 条件写和 SET NX 创建（含 insert、create_if_absent）不得因丢失回包而自动重放，也不得把未知结果报告为比较失败。

事务在 Redis 7.0 及以上的单节点客户端部署上受支持。比较失败按各接口原有约定返回；期望键缺失且目标值为空时，仅检查键是否缺失，两种模式均无需 DEL 权限。支持无脚本模式的版本中，保留有效期的替换必须保持原绝对到期点；剩余 0 毫秒时按条件冲突处理。一次操作内的脚本尝试、回退及重试使用同一 Redis 客户端；新的连接配置从下一次操作生效。客户端必须在同一连接收到 MULTI 成功回复后才发送事务内的命令。被监视的键发生变化时，重新读取并比较；有界重试耗尽抛出后端错误。迁移读取须在返回值之前检查大小，保持单键快照语义。

批量条件写须监视和校验批次内所有键，仅比较全部匹配才一次提交整批值。WATCH 路径需要 MSET 权限，与 Lua 路径一样以永久值替换原值。详见[Redis 无 Lua 兼容](../features/storage/F13-redis-no-lua-compat.md)。

| 能力端口 | 输入 / 输出与约束 |
|---|---|
| ShardResolver | 创建时 MemoryUnit → 合法 shard；公开只读 shards/default_shard；纯函数，不访问存储 |
| ShardLocator | Scope + unit_ids → active 的 id→shard 映射及未定位 id；批量部分结果，故障不得冒充未定位 |
| ConditionalKV | Scope + key/value → 原子 create、按完整期望值 replace/delete；多 key 部分读取返回已存在映射；存储侧当前时间；比较失败与后端故障区分 |
| ResourceDescriptor | 无凭据的规范化持久资源身份、端口类型、索引兼容描述；代理不改变身份；内存资源身份限定装配上下文。当前 PG / pgvector / openGauss 向量与全文（`dsn/schema/table`）/ MySQL / MariaDB KV 与全文、MariaDB 向量（DSN 中的数据库和配置的表名，形如 `host:port/database/table`，例如 `example.invalid:3306/memory/agent_memory_kv`，不含凭据）/ Redis / ES / SQLite / Milvus（`uri/collection`）/ nano-graphrag（工作目录）/ Neo4j（`uri/database`）/ KV 图声明；split 包装层要求各分片的非空描述互不相同 |
| ShardPrefilter | Scope + 查询 + shard 集合 → 截断前过滤的候选；系统/授权/用户谓词均 AND；标签由存储写入，不信任用户输入。当前由 pgvector / MariaDB 向量 / MySQL 与 MariaDB 全文 / openGauss 向量与全文 / Milvus / Elasticsearch，以及图后端内存 / nano-graphrag / Neo4j 声明（图：遍历可经过任意节点，只在收集结果时按标签过滤） |
| GroupedMemoryLinks | Scope + 记录身份 + 按 shard 分组引用 + 增量操作 → 逐项结果；原子 UNLINK、DELETE_IF_EMPTY；查询仅投影选中引用 |


### 逻辑视图与模式

KV 以归属记录控制可见性，记忆创建后归属固定；scan 覆盖全部逻辑可见键，scopes 去重，不暴露控制键及迁移旧副本。向量、全文、实体、图独立选择 shared/split。shared 前置过滤；split 查询所选物理资源；两者均在返回前验证归属，并从当前真源读取返回内容。

DomainStore 新增 `get_in_shards(scope, unit_ids, shards)`，返回 found/missing_ids/excluded_ids；`shards` 为空或含未配置的分片名时返回 `ValidationError`，不得把拼写错误表现为 excluded_ids；不得因单个缺失整批失败，也不得借 excluded_ids 绕过授权披露跨 Scope 存在性。普通 get 保持旧契约。Schema 属性与层级扩展采用相同约束。

`extensions["shards"]` 的语义由数据面拥有：`DomainStore` 提供 `requested_shards(extensions) -> frozenset[str] | None`，
检索层只透传扩展参数、不解析存储内部 key。默认实现只做形状判定（缺键 → `None`；`[]` / `None` / 非集合 /
空字符串成员 → `ValidationError`），启用分片的实现额外校验分片名已配置；启用的通道不支持分片时报
`UnsupportedStorageCapabilityError`，不得静默退回全量。

实体方法首参迁到 Scope；旧签名经有期限适配器，不能宣称具备分片或原子能力。`EntityStore.supports_complete_linked_enumeration` 显式声明能否完整枚举关联记忆（默认 false，第三方插件不会被误传 `complete=True`），包装层只在该能力为真时声明 `SHARD_RELOCATABLE`。实体契约以
`EntityStore.CONTRACT_VERSION` 版本化（v2 = Scope 首参 + 增量 `UNLINK` / `DELETE_IF_EMPTY`）：旧签名实现
不继承该属性，由适配器按版本识别，不靠方法签名自省。适配器无法履约的操作（如旧签名下的
`DELETE_IF_EMPTY`）必须如实计入失败结果，不得静默当作成功。

共享索引（向量 / 全文）由包装层写入的分片标签是 `system_metadata.storage_shard`：它落在既有
metadata 命名空间内，各后端沿用既有 metadata 索引与过滤路径，公共层不需要为 storage 增加内置字段。
该字段由 storage 覆盖调用方同名输入，用户 filters 只能与它取 AND。

### 图分片协议（已实现）

关联图节点 id 就是记忆 `unit_id`，节点属性不要求 `MemoryRef`。`GraphStore.seed_ids` 增加可选
`extensions`，`GraphRecaller` 把 `extensions["shards"]` 同时传给 `seed_ids` 与 `GraphQuery`；
未指定时保持原行为，普通后端不支持分片时明确报 `UnsupportedStorageCapabilityError`。

- **shared**：单图，包装层按节点 id 经 `ShardLocator` 查归属，在
  `Node.properties["storage_shard"]` 写标签；关联图节点就是记忆，**不存在公共节点**，查不到归属的写入直接 `ValidationError`。
  内层后端须声明 `SHARD_PREFILTER`，在**截断 `limit` 之前**按 `storage_shard` /
  `storage_shard_next` 过滤；遍历可以经过其它分片节点，只在返回结果时过滤（三个后端统一）。
  已删除记忆留下的无标签旧节点在带 `shards` 的查询中不返回。
- **split**：每个分片一个图存储，各分片的 `resource_descriptor()` 必须互不相同
  （Milvus 以 `uri/collection` 为向量物理身份）；节点归属缺失同样报 `ValidationError`，边只有两端落在同一分片才写入，
  跨分片的边丢弃（接受跨分片多跳丢失）；`search` / `seed_ids` 只访问选中分片，`get` 扇出全部图。
- **缺归属**：两种模式写入缺归属节点抛 `MissingShardPlacementError`（`ValidationError` 子类），后台构建可只跳过这一类可预期缺失。
- **搬迁中的写入**：`insert` / `update` 命中 `moving` 节点（含边端点）抛 `RelocationInProgressError`，
  不能覆盖 `storage_shard_next` 过渡标签；`delete` 同样拒绝 `moving` 节点，避免切换后目标副本"复活"。
- **搬迁（D16）**：shared 只改标签（`storage_shard_next` 过渡，`cleanup_unit` 转正或回滚），
  split 复制节点到目标图后删除源节点及其关联边；跟随开启搬迁的 KV 的图端口必须声明
  `SHARD_RELOCATABLE`。

**证据图不分片**：它的节点引用其他 Scope 的记忆，角色视图按 `incident_edges` 读取，不经过
`search`。`EvidenceGraphBuilder` 要求 `supports_incident_edges` 与
`supports_conditional_projection`；`shard_routed` 图包装层不声明这两项，配成证据图时构建失败。
不引入控制 KV、逻辑目录、每 Scope 写入占位、操作日志、提交代次或多引用节点 / split 占位节点。

Schema watermark 与派生索引均纳入迁移/备份/重建。图 split 不承诺跨物理图多跳完整；共享模式不构成独立资源隔离。未完成真实后端认证不得声明支持。

### 归属记录协议

KV 是分片归属的唯一事实来源：只有分片 KV 在 `insert` 新的 `/memory/` 记录时按 `ShardResolver` 决定分片，此后归属固定（粘性归属）；同 id 原地写（分片 KV 的 `update`）修改 `tier`、显式分片键等字段照常更新，记忆留在原分片。生成新 id 的写入（如 `SUPERSEDE`）是一次新的 `insert`，按新内容落位。向量 / 全文 / 实体经 `ShardLocator` 读取归属并跟随，不自行按规则判定。非 `/memory/` 的 key 写 `passthrough`。

**归属记录**：每条记忆在归属存储中有一条记录，key 为 `(scope, unit_id)`，值为 `{分片, 状态, 操作 token, 创建时间}`。

| 字段 | 约束 |
|---|---|
| 状态 | `pending`（插入进行中）/ `active`（已生效）/ `cleaning`（删除或对账清理进行中） |
| 操作 token | 每次创建归属时生成的随机值，只存在于归属记录中，用于区分不同的创建尝试；不扩散到数据 key 与索引 |
| 创建时间 | 存储侧时间（`ConditionalKV.now()`），只用于对账判断超期，不用于识别操作 |

数据 key 保持 `/memory/{unit_id}`，不带归属或代次信息。归属存储须声明 `CONDITIONAL_KV`；条件替换 / 删除比较整条归属值。

**可见性**：一条记忆可见，当且仅当其归属为 `active`，且归属指向的分片中存在 `/memory/{unit_id}`。分片表中没有 `active` 归属指向的数据（无主数据）、归属指向别的分片的数据（错放副本）对任何读取都不可见。

**协调规则**：

1. 归属只能原子创建；同一 id 同时只能存在一条归属，持有归属的 insert 至多一个。
2. 数据只用原子创建写入，遇到已有数据即中止，不覆写。
3. 删除与对账先持有自己的 `cleaning` 归属，持有期间删除数据，最后按自己的 token 条件删除归属。
4. 遗留的 `cleaning` 只能由创建它的操作完成，不在线接管；只在维护窗口、排空在途请求后由对账完成。
5. 超期 `pending` 由对账按完整值条件清理，不允许新的 insert 接管它的 id。
6. update 不参与协调：读到 `active` 后直接对分片表按 key 盲写，语义与单表 `KVStore.update` 相同。
7. 协调全部依赖存储侧原子条件操作，不使用锁。

| 操作 | 步骤 | 并发与失败 |
|---|---|---|
| `insert` | ① 求分片 S、生成 token；② 原子创建 `pending`；③ 在 S 中原子创建数据；④ 条件替换为 `active`，成功才返回成功 | ② 已有任何状态的归属 → `ConflictError`；③ 已有数据或后端失败 → 条件删除自己的 `pending` 后报错；④ 失败（归属已被删除或清理）→ insert 失败，已写数据成为不可见的无主数据 |
| `update` | 读归属，须为 `active`；对 S 中数据执行 `update` | 无归属或非 `active` → `NotFoundError`；数据已被并发删除 → 内层 `NotFoundError` |
| `delete` | ① 读归属；② 条件替换为自己的 `cleaning`；③ 删除数据；④ 按 token 条件删除归属 | 无归属 → 幂等成功；② 失败重读重试；读到他人的 `cleaning` → 视为删除已在进行并返回成功；对 `pending` 同样生效，进行中的 insert 在 ④ 失败 |
| `get` / `exists` / `mget` | 读归属，为 `active` 才读 S | `pending`、`cleaning`、无归属、数据缺失都按不存在处理；`mget` 保持任一缺失整批 `NotFoundError` |

**保证**：同一 id 同时至多一次 insert 成功；insert 返回成功的记忆在被删除前一直可见，内容为该次 insert 或其后某次 update 的内容；delete 返回成功后该记忆不可见；失效的 insert 不能提交归属，也不能覆盖已有数据，其晚到写入的内容不会可见。

**不保证**：update 不拒绝跨「删除后同 id 重新插入」的陈旧写入（与单表相同）；失效在途 insert 的晚到写入会占住数据位置，使同 id 的下一次 insert 失败直到对账清理；遗留 `cleaning` 在维护窗口清理前该 id 无法重新插入；并发 insert 同一 id 时，赢家在提交前失败会使两者都失败。insert 不是幂等的：响应丢失后重试，若首次已成功返回 `ConflictError`。删除完成后允许以同一 id 重新插入，可能落到不同分片。

**派生索引写入契约**（向量 / 全文 / 实体）：

| 操作 | 约束 |
|---|---|
| insert / update | 记录 id 必须由 `metadata.unit_id` 派生（等于 `unit_id`，或以 `unit_id` 加 `-` / `:` 开头），否则拒绝；按 `active` 归属写入，定位不到的记录失败，不落默认分片；不到其它分片删除同 id 记录 |
| delete | 按 id 在各分片幂等删除 |
| get | 按 id 扇出到各分片，缺失语义同内层实现 |
| 批量 | 按分片分组写入；某组失败不回滚成功组，返回失败记录列表 |

检索返回的内容一律回读当前真源，索引记录只用于召回与排序。派生索引中归属分片与所在表不一致的残留记录、KV 错放副本不在在线对账范围内，只在维护窗口处理。

### 改路由字段后的搬迁协议（已实现）

本小节是 [F09 D16](../features/storage/F09-logical-sharding.md#d16-改路由字段后的自动搬迁已实现) 的契约。开关 `kv_store.<name>.params.relocate_on_update`（布尔，默认 `false`）；为 `false` 时归属记录序列化与上文完全一致，下列状态与字段都不出现。

**归属记录扩展**

| 字段 / 状态 | 约束 |
|---|---|
| 状态 `moving` | 搬迁进行中；记录源分片 `source` 与目标分片 `relocate_to`；`shard` 仍为源分片 |
| `relocate_to` | `active` 上表示「待搬迁到该分片」；`moving` 上表示搬迁目标 |
| `step` | 仅 `moving` 使用，取 `copy_kv` / `copy_derived` / `switch` / `rollback`；每步开始前持久化。切换后进入 `active(cleanup_from)`，清理进度即 `cleanup_from` 是否存在 |
| `cleanup_from` | 仅 `active` 使用，表示已切换、源分片仍待清理 |
| `failures` | 连续搬迁失败次数；达到 `relocate_max_failures` 时清除标记 |
| `mark_digest` | 打标记时写入正文的 sha256；搬迁开始后与源分片当前正文比对，不一致即按当前真源重新裁决 |
| `claim` / `claimed_at` | 仅 `active(cleanup_from)` 使用：清理执行权 token 与领取时间，切换时随同一次条件替换写入 |

可选字段为空时不序列化；条件替换 / 删除仍比较整条归属值。打标记只改 `relocate_to` / `mark_digest` / `failures`，清理只改 `cleanup_from` / `claim` / `claimed_at`，两者都基于最新记录做字段替换，不得覆盖对方字段。

**可见性**：一条记忆可见，当且仅当其归属为 `active` 或 `moving`，且归属的 `shard` 指向的分片中存在数据。`moving` 期间以源分片为准；目标分片中的副本在切换前视为错放副本。

**定位**：`ShardLocator.locate` 把 `moving` 的 id 计入 `found`（值为源分片），同时放入结果的 `moving` 集合；派生写入遇到 `moving` 中的 id，该条以 `RelocationInProgressError` 失败。

**触发**：`ShardResolver.resolve_on_update(old: MemoryUnit, new: MemoryUnit, current: str) -> str | None`，返回需要搬去的分片，`None` 表示不搬。默认实现：

1. `shard_from` 字段在 `new` 中有值 → 以该值为目标；
2. `shard_from` 字段在 `old` 中有值而在 `new` 中缺失 / `None` / 空串 → `None`；
3. 其余按 `resolve(new)` 求值；
4. 目标等于 `current` → `None`；目标为 `retiring` 分片时由分片 KV 在打标记前拒绝并告警（`resolve_on_update` 本身不读拓扑）。

只在分片 KV 的 `update` 写入成功后求值；不同于当前标记（目标或 `mark_digest`）时以条件替换写入 `relocate_to` 与本次写入正文的 `mark_digest`，求得 `None` 时清除已有标记。条件替换失败不影响 update 本身的结果。**清除标记也要绑定数据版本**：只有本次写入的正文仍是源分片当前内容时才清除；CAS 重试读到的记录已被更晚的写入标记过（正文摘要不同）时保留该标记，旧请求不能取消新意图。

**操作语义**

| 操作 | 归属为 `active(relocate_to)` | 归属为 `moving` | 归属为 `active(cleanup_from)` |
|---|---|---|---|
| `get` / `exists` / `mget` / `scan` / `list` | 读 `shard` | 读源分片 | 读 `shard`（目标分片） |
| `update` | 正常，可改写或清除标记 | `RelocationInProgressError` | 正常 |
| `delete` | 正常，标记随归属删除 | `RelocationInProgressError` | 存在 `claim` 时 `RelocationInProgressError`；否则正常，持有 `cleaning` 期间一并删除 `cleanup_from` 分片中的数据 |
| 同 id `insert` | `ConflictError`（与现有一致） | `ConflictError` | `ConflictError` |

`RelocationInProgressError` 是 `ConflictError` 的子类，HTTP 映射 409，表示可在稍后重试；消息不暴露源 / 目标分片之外的信息。

**待搬迁索引**：有搬迁工作的记忆（带 `relocate_to` / `cleanup_from` 或处于 `moving`）另在归属存储同 Scope 写一条 `/__shard_placement/relocation/<unit_id>`，值为写入时间与随机串。先写索引、再写标记；索引刷新遇到 CAS 冲突必须重读后重试创建 / 替换，不能假定「另一个写者已刷新」——旧清理任务可能刚按旧值删除了它；重试仍失败时不写标记，避免产生没有索引、永不被处理的搬迁。`relocate_pending` 只扫描这些条目。索引不是权威状态：执行者先读索引值、再读归属记录；指向的记录已无工作且索引超过 `stale_after` 时，按读到的值条件删除；搬迁完成后同样按**本轮读到的值**条件删除，期间被新标记刷新过的索引必须保留。对账、退役校验与外部扫描跳过该子前缀。

**update 写后复核**（开关打开时）：分片 KV 的 `update` 写入数据后重读归属；若与写前读到的不是同一次生效占有（状态非 `active`，或 token / 分片变化），返回 `RelocationInProgressError`，由调用方重试。写源分片时数据已不存在且归属已换主，同样返回该错误而不是 `NotFoundError`。打标记的条件替换失败时重读一次：同一占有只是标记变化则按最新记录重试，已换主则返回该错误。

**执行**（`relocate_pending(*, scope=None, limit=100, min_age=None, recover_stale=False, stale_after=None)`，由分片 KV 的控制面提供，非 MemoryAPI 方法；`min_age` 缺省取装配参数 `relocate_min_age`，默认 30 秒）：

| 步骤 | 动作 | 失败处理 |
|---|---|---|
| 开始 | 对 `relocate_to` 标记已超过 `min_age`、且不带 `cleanup_from` 的 `active` 记录，条件替换为 `moving(step=copy_kv)` 并生成新 token | 条件替换失败 → 跳过（已被并发修改或由其他执行者处理） |
| 校验标记 | 持有 `moving` 读源正文，与 `mark_digest` 比对 | 不一致 → 按当前正文 `resolve_on_update(new, new, 源)` 重新求目标，条件替换回 `active(源)` 并重新排队（目标为空则清除标记），不计失败 |
| `copy_kv` | 读源数据与剩余 TTL，在目标分片原子创建 | TTL 无法给出、目标已有不同内容 → 回滚 |
| `copy_derived` | 对每个声明 `SHARD_RELOCATABLE` 的派生端口调用 `relocate_unit` | 任一失败 → 回滚 |
| `switch` | 先确认源数据仍等于复制时的版本、且目标 KV 副本存在并与源一致，再条件替换为 `active(shard=目标, cleanup_from=源, claim=新 token)` | 源数据已被改写 → 回滚（不计失败，下一轮按新内容重新裁决）；目标副本缺失 / 不一致 → 回滚（绝不切换）；条件替换失败 → 保持 `moving`，按遗留处理 |
| `cleanup` | 持有 `claim`：各端口 `cleanup_unit(源)`，删除源分片数据，仅当记录的 `claim` 仍为本执行者时去掉 `cleanup_from` / `claim` | 失败 → 释放 `claim`、保留 `cleanup_from`，下次重新领取后继续；`claim` 未释放（执行者崩溃）且超过 `stale_after` 时只在 `recover_stale=True` 接管 |

回滚：**开始前先把 `step` 条件替换为 `rollback`**，再各端口 `cleanup_unit(目标)`、最后删除目标分片 KV 副本（派生清理失败时保留目标副本，维护恢复仍可复核），条件替换回 `active(shard=源, relocate_to=目标, failures+1)`，标记时间重置。`failures` 达到 `relocate_max_failures`（默认 5）时改为清除标记与索引（报告计入 `abandoned`）。回滚失败时保持 `moving`。

重新分区（`repartition_unit`）在开关打开时复用同一状态机：先打标记再执行，未完成则抛错且归属保持在源分片，不会出现 KV 已切换、派生记录仍在旧分片的状态；开关关闭时保持只搬 KV 的旧行为。

遗留 `moving`（`now - created_at > stale_after`）只能由创建它的执行者完成；在线执行只计数，`recover_stale=True` 仅在维护窗口、排空在途操作后使用：`step` 早于 `switch` 回滚。`step=switch` 前滚前必须复核目标 KV 副本存在且（源仍在时）与源一致，不满足就按回滚处理（防止目标副本写入丢失或内容不一致时切到空目标并删除唯一有效数据）；回滚一开始就持久化 `step=rollback`，因此不会出现「回滚做了一半却停在 `step=switch`」。`step=rollback` 的记录一律继续回滚、绝不前滚：此时目标派生记录可能已被删除，前滚会清理源分片并永久丢掉唯一派生索引。在线对账跳过 `moving`。

复制 KV 必须保留剩余 TTL；`remaining_ttl` 返回 `None` 时不得写成永久记录。目标分片为 `retiring` 时不开始搬迁。

**派生端口能力**

| 能力 | 方法 | 约束 |
|---|---|---|
| `UNIT_RECORD_LOOKUP`（后端） | `record_ids_for_units(scope, unit_ids) -> dict[str, list[str]]` | 按记录 `metadata.unit_id` 精确匹配，Scope 五维精确；覆盖分块与 L0 / L1 记录；不存在的 unit_id 不出现在结果中；**必须读到写入后已返回成功的全部记录**（近实时后端先刷新、弱一致后端用强一致查询）且不得静默截断（超出后端单次上限时报错）；未声明时调用抛 `UnsupportedStorageCapabilityError` |
| `SHARD_RELOCATABLE`（分片包装层） | `relocate_unit(scope, unit_id, source, target) -> None`；`cleanup_unit(scope, unit_id, shard) -> None` | 二者幂等；`relocate_unit` 读取源记录必须覆盖 ID 枚举的全集（强一致读 / 完整枚举），少任何一条即抛 `BackendError` 并拒绝搬迁；`relocate_unit` 原样复制记录（含 embedding、正文与 metadata），不删除、不改写源分片上的记录与关联：共享模式只写过渡标签 `system_metadata.storage_shard_next=目标`，实体只追加目标关联（共享模式追加目标分组）；`cleanup_unit(源)` 才删除源分片记录、把共享记录的分片标签改为目标并去掉过渡标签、按分组解除源关联；`cleanup_unit(目标)`（回滚）只去掉指向目标的过渡标签 / 目标分组；不跨分片盲删；批量写入结果中 `failed_ids` 非空时抛 `BackendError`；内层后端须声明 `UNIT_RECORD_LOOKUP` 才可声明本能力。搬迁读取用 `VectorStore.get_for_relocation`、写入用 `insert_for_relocation`（默认等价 `get` / `insert`，强一致后端覆写为强一致读与强一致冲突预检），读回记录必须覆盖全部 id，否则拒绝；实体包装层只在内层 `supports_complete_linked_enumeration` 为真时声明本能力 |

**共享模式检索过滤**：开关打开时，共享派生端口的分片过滤为「`system_metadata.storage_shard` 命中或 `system_metadata.storage_shard_next` 命中」，再由归属校验决定可见性，保证切换前后记录在当前归属分片上始终可被检索到。后端须对 `storage_shard_next` 建与 `storage_shard` 相同的过滤索引。

**分组关联**（`GROUPED_LINKS`）：`UNLINK` 携带 `memory_shards` 时只从对应分组移除该记忆；记忆仍属于其它分组时保留在 `linked_memory_ids` 中。

**装配**：派生端口按 `locator_name()` 绑定到对应的分片 KV，同一端口经别名重复出现只绑定一次。某个分片 KV 的 `relocate_on_update=true` 时，跟随它的 `shard_routed` 派生端口必须声明 `SHARD_RELOCATABLE`，否则启动失败；未开启的 KV 不绑定派生端口。新方法不加入 `KVStore` / `VectorStore` / `FulltextStore` / `EntityStore` 的抽象方法，只通过能力声明提供。

**保证**：同一记忆任一时刻只有一个可见副本；`relocate_pending` 返回 moved 的记忆，此后读取与按分片检索都以目标分片为准；搬迁不改变记忆内容与剩余 TTL；被 `RelocationInProgressError` 拒绝的写入未生效。

**不保证**：改字段后到新分片可见的延迟；派生写入若在打标记前已定位到源分片、却在复制之后才落地，目标分片的派生记录可能是复制时的版本（只影响召回与排序，返回内容回读真源）；遗留 `moving` 在维护窗口恢复前该记忆保持只读；遗留 `claim` 在维护窗口恢复前该记忆不能 delete、不能开始新搬迁。


## 群体文档坐标

群体长期文档使用 `memory/team_memory/{projects,teams,groups,agents}/{encoded_key}/MEMORY.md`。群体项目日记使用 `memory/team_memory/projects/{encoded_key}/daily_memory/YYYY-MM-DD.md`，普通项目日记使用 `memory/{project}/daily_memory/YYYY-MM-DD.md`。团队和 Group 目录键独立于项目。专家键中的冒号显示为下划线，字面下划线以百分号编码区分，原始专家身份可从规范路径反推。结构化落点标记和群体文档路径均可识别群体条目。已识别的群体条目若缺少布尔分享状态，按未分享处理。按已授权作者 scope 做内容哈希反查后精确核对文件名。通过 API 更新共享正文时，原条目所在 scope 是版本链的写入范围。

群体项目日记继续按项目和日期共用 Markdown。project、team、group 和 shareable 由影子索引保留，正文文件无需额外标记。显式文档编辑沿用原条目的来源坐标。文件仍存在时，看门狗保留旧索引，仅在能确认同一用户归属时恢复手改的新正文，并清空 team 和 group。凭据分类按可能被改写的原条目保守继承。
日期文件名在 Windows 上忽略扩展名大小写，在 POSIX 上仍要求小写 `.md`。

不同来源坐标的独立新增可在同一群体日记文件中产生完全相同的正文块。对这些独立条目的改写、遗忘或删除要求正文块与有效索引条目能唯一对应。多个块匹配同一正文，或仅剩一个块但仍对应多个有效索引条目时，拒绝操作。若文件内已无该正文，授权的遗忘或删除可按目标 ID 清理其残留索引。

Shadow 使用项目投影及 JSON 元数据判定团队、Group 和分享状态。归属字段缺省为空串；普通文档缺分享信息时视为可分享，群体目录缺显式分享信息时视为不可分享。前置 SQLite 筛选与回读使用同样的缺省规则。成员名册及主体反查通过同一个 CAS 更新保存在文档根下的持久 SQLite KV 中。

### #472 上游基线文档坐标

文档 read/edit/restore 的存储窄端口追加 keyword-only `team=""`；省略保持原路径。
非空 team 只用于 MEMORY.md，须为 `{project}--{24位小写十六进制摘要}`，项目须与显式 project 一致，禁止路径分隔符和点目录。对应 `memory/teams/{team}/MEMORY.md`。
团队单元使用 memory_class=team_memory。Shadow 将 memory_class/team 编译为 SQL 过滤；全文在截断前执行。
向量中，单独或 AND 中的 `memory_class != team_memory` 不要求候选截断前过滤；没有其他 ID、类别、团队约束时，允许复用过采样候选后过滤，结果可能不足 top_k，不保证补取。类别等值、团队和 ID 等约束仍先筛选再计算距离；OR/NOT 组合沿用原路径。
读文档通过内容 hash 找到单元后还须核对 md_filename；不同文件的相同内容不能扩展读取集合。看门狗、补偿和版本替换从同一规范路径恢复坐标。

### 文档数据面的经验条目

经验文档必须保留条目 ID、正文和重建影子索引所需的完整作用域。经验文档读写和索引重建
使用 Markdown 根下的 `memory/experience/EXPERIENCE.md`，同一文件内所有条目必须属于同一组织和空间。
文档数据面枚举作用域时由影子索引按记忆类型筛选；同时含经验和普通条目的作用域可出现在两个数据面。
Swarm 内置 SDK 的经验文档模式将可用技能直接写入宿主技能库的 `SKILL.md`，由宿主发现并加载。
经验文档数据面按完整作用域读写，普通文档列表不合并经验条目。
经验 Markdown 写正文列表；同目录隐藏元数据文件记录条目顺序、ID、作用域和重建索引所需字段。
读取和重建时配对校验；可唯一匹配剩余条目的 Markdown 删除会同步移除索引。

### 共享画像编辑的可选数据面契约

`DomainStore.edit_shared_profile(scope, old_text, new_text, *, profile_scopes, access=None)`
仅用于 API 逐个鉴权后的 USER.md 共享编辑。实现须校验同 org/space/user/session 边界、
失效授权集合内的全部旧副本，并保证失败时不留下部分更新。默认实现抛
`UnsupportedStorageCapabilityError`，不降级为单 Scope 编辑。RoutingDomainStore 委托
活动数据面的同名契约。普通 `edit_md_file` 的原参数保持不变，Engine 不额外传实现私有参数。
受保护文档按已提交快照中的块 ID 定位唯一匹配并核对原 Scope，旧 USER.md 条目的编辑失效标记
随同新版本提交。

## 本机视频资源台账

视频资源目录保存独立 SQLite 台账和图片文件，台账记录完整 Scope、资源 ID、关联 MemoryUnit ID、解析与归档状态、版本和哈希。正文与 tags 不另建权威副本，资源详情回读记忆真源。视频台账不是新的记忆 StoreManager 端口。

媒体台账以事务更新，资源使用非阻塞跨进程租约。受管副本目录不得递归落入其他 Scope 的导入根；只能删除系统创建的受管副本，禁止删除调用方源文件。不确定提交须保守保留，不从“没有回执”推断“没有记忆”。

本机视频资源台账使用WAL日志模式及15秒有界写锁等待，多线程/多进程写入仍由SQLite事务串行化，跨进程资源排他仍由资源租约保证。

### 内部文档块筛选

领域存储的 `read_md_file` 可接收内部关键字参数 `body_contains: str | None = None`。非 None 时仅返回实际 Markdown 单个块正文包含完整选择器的索引单元；不得将不同块的行拼接匹配。该参数不能与 `line_range` 同用，混用抛 `ValidationError`。仍执行读取授权、Scope、文档路径及生命周期过滤；共享删除的最终唯一性和归属在存储写窗口重新校验。普通读取默认行为不变，公开 MemoryAPI 不增加此参数。

## KV 媒体版本

完整 Scope 是每次读写的物理命名空间。/media/by-source/image/{sha256(canonical_source_ref)}
有效记录存 asset_id、active_revision、generation 与对应 MemoryUnit，是唯一生效真源；硬删后仅保留 asset_id、generation、deleted 的最小墓碑。
/memory/{asset_id} 为不可变来源别名；media_revision KV 视图在普通 get/list/update/delete
中解析或更新同一生效记录，因此 CAS 同时发布正文及原件版本，不依赖多键事务。

/media/assets/{asset_id}/revisions/{rev}/original 保存有界原图 bytes；同 revision 的 /manifest
保存 MIME、size_bytes、sha256、original_key 和 chunks 清单。较大原件存于 original/chunks/{n}，
通过 original 逻辑键及 manifest 读取。analysis 附件同理，保存正文及文字/整图向量。
所有分块写完并读回核验才发布，失败留下不可见候选，旧版本继续可读。原件 bytes/凭据
不进入日志，不默认 Base64 嵌入正文或公开 JSON。KV key 不授予权限。

必须验证原子单值 CAS、单值大小、分块大小、单 revision 容量与固定持久命名空间。
SQLite fixed_path 或 PostgreSQL fixed_connection 可作持久后端；测试内存须显式
allow_volatile=true。不改变既有 FS 抽象，远端 KV 媒体不要求持久本地 FS。

media_revision KV 视图保留普通记录的 compare_exchange、compare_and_swap_many、原子批处理声明及 TTL 查询能力，不能使普通 TEXT 的条件更新或原子遗忘退化。图片别名不允许被通用条件操作覆盖，仍通过媒体发布边界。

### 图片卡片预览与普通记录共存

同 revision 的 `/preview` 保存 JPEG 展示副本及清单：先按 EXIF 定向，最长边不超过 1600 像素、编码不超过 512 KiB，透明底合成白色。原始证据和 media_sha256 保留原图含义。预览与原件、正文、向量一起准备并核验，之后才 CAS 发布；读取不能将不同 revision 混用。
接入图片视图必须保留普通持久 KV 及其记录，不能用新图片库替换原库。普通 Markdown 与图片 KV 可共用领域存储：图片在 KV 中读取、计数及更新生命周期，普通文档仍由 Markdown/shadow 提供。


## 音频直接写入与 KV 证据

音频原件与双附件使用 scoped KV 的 /media/assets/{asset}/revisions/{analysis}/... 版本布局及有界分块清单；全部写完核验后条件发布 /media/by-source/audio/{source_hash}。分析清单及来源映射不假设多键原子性；未完成发布不进入检索/播放，旧 ID 绑定原分析版本。

音频来源映射 CAS 成功后写入绑定分析清单摘要的不可变 published 标记；公开证据和项级提交要求该标记。曾成功发布的旧分析重试只复用其版本，不回退当前来源映射；仅有候选分析清单不能证明发布成功。


## 音频上传与 Portal 播放

Portal 音频上传和 Swarm 音频 profile 显式保留原件至同分析 revision 的 scoped KV。32 MiB 是 Portal 的上传/播放及共享信封预算，不改变核心音频存储的可配置上限。原件与双附件完成核验后发布，重启播放不重跑模型。普通 add 的 retain_original 默认仍为 false。


## 多模态 revision 扩展边界

图片附件分别保存 text_vector_space 和 vector_space；旧附件缺少文字空间时拒绝文字向量召回，需 rebuild。删除由已装配 MediaRevisionStore 核对 expected_revision 后 CAS。重建读取有效 revision 的受控原件生成双向量，经 CAS 发布，失败不覆盖旧数据。模型端点、名称、维数及相关参数构成稳定配置身份；服务商原地换权重无法自动检测，应使用固定模型版本并显式重建。


## 媒体检视整改边界

媒体 HARD 清理复用注入的 scoped KV，保留不含媒体明文的 source 摘要墓碑和 /media/purged/{asset_id} 防复活标记。媒体块及证据目录写入通过同一单键 CAS 状态登记在途写入；清理先关闭准入，有在途写入则显式 ConflictError，写入退出后重试清理。进程在登记后崩溃可能留下需核对的在途状态，禁止按超时猜测并误报清理成功。删除错误传播，重复调用可继续。来源映射按预期原值 CAS 删除，不能覆盖其他 asset 的并发重新绑定。该契约指通过 KV 后端删除记录，不承诺第三方后端的备份、事务日志或底层介质取证擦除。
