# Agent Memory Storage（存储层）

`delete_md_file` 仅删除可在授权 Scope 内定位到 active shadow 的完整块；按 ID 删除时用标题消除重复正文歧义，无法唯一定位则拒绝。多行块清理其全部关联单元。

**规约文档**：[S06-storage.md](../../docs/specs/S06-storage.md)

> 本文档只记录相对稳定的模块本地规约（职责边界、行为铁律、本地约束）。特性设计与方案取舍记录在 `docs/features/` 下。

存储层分**管理面**（`StoreManager`：能力发现、命名端口暴露、统一授权代理、健康聚合）
与**数据面**（`DomainStore`：MemoryUnit 领域 CRUD 与检索适配）两个独立 ABC；默认实现
`CompositeStoreManager` + `CompositeDomainStore`。全局唯一 manager 由 `globals.store_manager`
指名（F07）。管理面暴露九类 Store 端口（KV/VECTOR/FULLTEXT/GRAPH/FUSION/FS/ENTITY/MARKDOWN/DOCUMENT_SHADOW）与
命名数据面，二者是同层级的受管成员（同构的 `xxx(name)` / `has_xxx(name)` 入口）。
底层 Store 统一 CRUD 动词（insert/delete/update/get）和检索型 `search`。
**scope 隔离是存储层的原生职责**（ENTITY 端口自 F09 起同样以 `Scope` 为首参，见铁律 1）。


文档读取的内部 `body_contains` 选择器先按真实 Markdown 块的完整正文子串筛选，再反查作用域内的逐行索引；不能与 `line_range` 同用。共享删除以此定位文件，并在写窗口重新验证块及索引归属。

## 模块地图

| 文件 | 职责 |
|---|---|
| `graph_impl/kv_graph_store.py` | 持久 KV 图投影与邻接查询；旧邻接不决定删除新边 |
| `store_manager.py` | 管理面契约 `StoreManager`（端口单一入口 `kv(name)`/`has_kv(name)` 等、`domain_store(name)`/`has_domain_store(name)`、能力/健康聚合）+ `StoreManagerProducer`（TOP_NAME=`store_manager`；`resolve` 按 params → `globals.store_manager` → default 三级链解析全局唯一 manager，不做匿名兜底）+ `resolve_name`（消费者具名端口/数据面选择键统一读取：params 直读、拒 inline dict）+ `StorageCapability` |
| `domain_store.py` | 数据面契约 `DomainStore`（MemoryUnit 领域操作：`add`/`update` 带 `IndexWriteMode`、`delete` 带 `IndexRemoveMode`、get/get_for_recall/list/scopes、`requested_shards`（`extensions["shards"]` 的语义归属）、recall/recall_and_get/retrieve/preferred_retrieval_pipeline、`read_md_file`/`edit_md_file`（F08 md 文件级读写，仅文档模式））+ `DomainStoreProducer`（非平级 YAML 入口，由 manager 工厂内构建）。原文不在此列——由构建层注入独立 `KVStore` 自行读写 |
| `security.py` | StorageSecurity 通用授权、StoreSecurity 数据保护能力标识及公开 StoreEncryptionBinding 依赖契约 |
| `base.py` | BaseStore 基类：所有存储后端的自描述契约（store_type / health / capabilities / resource_descriptor / connection_budget / connection_dependencies） |
| `capability.py` | Store 级能力声明（F09）：`StoreCapability` 枚举（conditional_kv / shard_locator / shard_routed / shard_placement / atomic_unlink / grouped_links / shard_prefilter / resource_descriptor / unit_record_lookup / shard_relocatable / batch_search / project_shared_memory）与 `require_capability` / `capabilities_of`；能力是装配期固定的实例事实，缺失统一抛 `UnsupportedStorageCapabilityError` |
| `shard_routing.py` | 分片路由与定位契约（F09 D2/D6）：`ShardResolver` ABC（`resolve` + `resolve_on_update`）+ `RuleBasedShardResolver`（有序规则 + shard_from + default_shard + on_unknown，启动校验路由字段；`resolve_on_update` 显式分片键被删除不搬）+ `ShardResolverProducer`（`shard_resolver` 命名空间，`rule_based` 自注册）、`ShardLocator` ABC、`ShardLocation` 部分结果（`found` / `unlocated` / `moving`）、保留前缀常量 |
| `shard_search.py` | 分片检索共用件（F09 D8/D11/D13）：`parse_shards` 是 `extensions["shards"]` 形状判定的唯一实现（`[]`/`None`/空字符串成员报错），`selected_shards` 叠加已配置集合校验、`configured_shards` 按 `SHARD_LOCATOR` 能力读取分片集合、`with_shard_filter` 共享索引前置过滤、`merge_scored` 跨索引按分数合并去重、`unit_id_from_metadata` 记录 id 绑定校验、`require_distinct_shard_resources` 校验 split 各分片物理标识不重复、`LazyShardLocator` 装配期绑定桩（未绑定即报不支持，不运行期解析） |
| `shard_port.py` | 分片装配期协议（F09 D12/D13）：`ShardRoutedPort`（`shards` / `locator_name` / `shard_descriptors`，`SHARD_ROUTED` 即承诺实现）、`ShardLocatorConsumer`（`bind_shard_locator`）、`ShardPlacementOwner`（`register_topology` / `read_topology` / `relocation_enabled` / `bind_relocatable_ports`，`SHARD_PLACEMENT`）、`ShardDependencyRebinder`（`rebind_dependencies`；声明 `SHARD_ROUTED` 的 KV 端口在统一加密开启时必须实现，否则拒绝启动）。装配器与加密准入只按能力取端口、按协议访问，不 `getattr` 探测方法 |
| `collective_members.py` | 文档根下的群体成员真源，原子维护维度名册与主体反查；装配恢复保留已移出状态 |
| `types.py` | 存储层数据类型：`IndexWriteMode`/`IndexRemoveMode` 写删语义枚举、KVMemoryListResult/VectorRecord/Document/Node/Edge/FusionRecord/FileStat 等 |
| `_schema_property_index.py` | Schema Entity → Property MemoryUnit ID 的 KV 派生反向索引；以 Scope watermark 作为全量回填提交标记，membership/pointer 支持幂等更新与硬删；canonical identity 按 `schema_entity_id` → `schema_entity_key` → `type::name` 解析且要求非空 `schema_property_name`；支持按 Scope 批量反查（`lookup_batch` 按实体数阈值分流：≤阈值走窄前缀、>阈值走一次全 Scope scan）；不缓存 watermark——派生索引在检索/构建/演进多实例间维护，缓存会让 invalidate 失效后读者仍信任派生索引；失效先写 `needs-repair` 再删 watermark，双故障下读侧仍回退真源，成功提交清标记；`indexed=True` 但 membership 为空时，消费方（检索层 `schema_temporal/reader.py` 的 `_list_properties`、冲突巩固）回退真源复核，覆盖并发写窗口的主要漏召场景；旧版本坏数据用 `repair_scope()` 清该 scope 全部 exclusion、失效后立即重建（重建失败保留 needs-repair），入口为维护命令 `repair-schema-index` |
| `migration.py` | 受保护插件的可选明文记忆维护契约，插件声明枚举、物理身份和原子转换，不依赖实现私有状态 |
| `privacy.py` / `privacy_impl/` | PrivacyStore 私有状态契约及 Producer；KVPrivacyStore 以独立 KVStore 的原子条件写维护完整 Scope 状态，SQLitePrivacyStore 保留旧专用库兼容；EncryptedPrivacyStore 复用密码学能力保护片段和清单；安全模块独立持有，不进入管理面九类普通端口或 DomainStore 召回 |
| `kv.py` | 支持原子批写的 KV 通过 compare_and_swap_many 比较全部旧值后一起写回。授权代理兼容直接传入写入列表及显式指定归属域两种调用，逐项校验权限。KVStore 接口：键值存储，统一 CRUD + MemoryUnit 列表查询 + 范围枚举；共享读 helper 三件——`load_memory_unit(raw, scope, key)` 解码隔离（坏字节记 warning 后返 `None`），`load_units(kv, scope, unit_ids)` 点读（缺失省略/保序/不去重/零过滤），`list_units(kv, scope, **list kwargs) -> (items, count)` 列表读（`kv.list` + 反序列化，过滤/计数/分页语义由 `KVStore.list` 契约承担）；另定义 `ConditionalKV` 能力契约（原子创建 / 整值条件替换与删除 / 批量部分读 / 存储侧时间 / 范围枚举） |
| `vector.py` | VectorStore 接口：向量存储，统一 CRUD + 可选 `upsert` + ANN 检索 + 可选 `recall` + `score_higher_is_better`/`similarity_metric`（`"cosine"`/`"ip"`/`None`）量纲元信息；另定义可选 `BatchSearchableVectorStore(Protocol)` 及代理兼容解析辅助 `resolve_search_batch` 供声明 `StoreCapability.BATCH_SEARCH` 的原生批查后端实现 |
| `graph.py` | GraphStore 接口：属性图存储，节点与边统一 CRUD + 邻域遍历 |
| `fulltext.py` | FulltextStore 接口：全文倒排索引存储，统一 CRUD + 关键词检索（BM25）+ 可选 recall payload；未实现默认抛 NotImplementedError |
| `fusion.py` | FusionStore 接口：融合存储（向量+倒排+正排一体） |
| `fs.py` | FSStore 接口：文件系统存储（原始负载/二进制资产）；可选 object_id 能力为加密提供稳定对象标识 |
| `encryption.py` | PR1-1 的 StoreManager 装配保护：全部具名 KV/FS 包装、公开依赖契约去重、可配置 Producer 包装与缓存回填；公共 manager 保护清单准入检查 |
| `entity_store.py` | EntityStore 端口契约（**StorageCapability 第七席位 ENTITY**）：`scope: Scope` 首参（F09 起与其它 Store 对齐，后端内部派生 `space_id` routing）+ `EntityStoreFilters` 隔离 + 可选 `shards` + 增量 `UNLINK` / `DELETE_IF_EMPTY` + `CONTRACT_VERSION`（v2；旧签名适配器据此识别新契约实现，不猜方法签名）+ `supports_complete_linked_enumeration`（搬迁完整枚举显式能力，默认 false）+ `supports_semantic_search`（向量 kNN 语义检索能力，默认 true，hash-only 后端覆写为 false）；授权由 `_AuthorizedEntityStoreProxy` 按 batch 逐条动作推导 |
| `_support.py` | 后端实现共用：物理资源标识脱敏（`sanitize_resource_id`）、异常归一（`wrap_backend`）、scope 派生（`scope_dims`/`scope_segments`；版本化命名空间 `scope_namespace`（含逆变换 `scope_namespace_logical_id` 与最坏转义膨胀上限 `scope_namespace_max_length`）/`scope_path_parts`/`scope_namespace_key`，段单射并拒绝路径不安全取值，FS 以完整 scope 的 SHA-256 摘要作目录名）、SSL 配置读取（`read_ssl_config`）、已选后端依赖预加载（`preload_backend`）；`SslConfig` 与 scheme 校验复用 `common._support` |
| `_es_client.py` | ES 客户端版本兼容层（F11，7.10.x~8.x 双路径）：`resolve_api_style`（配置 `api_style` auto\|7\|8，**缺省默认 `"8"` 不探测**；显式 auto 经独立 httpx `GET /` 探测服务端大版本——按序尝试全部 hosts、携带已配置 basic/api_key 凭据、401/403 报安全集群指引、major<7（ES 6.x/OpenSearch）显式拒绝，显式值直通不探测）+ `verify_client_major_version`（已装 elasticsearch-py 大版本与风格错配装配期 fail-fast，报错带安装指引）+ `build_es_client`（8 官方直连 / 7 包 `Es7Client`，认证参数按版本翻译 `basic_auth`/`http_auth`）+ `Es7Client`（包装 7.x 客户端、对外暴露 8.x 方法签名、内部翻译 body 风格 search/mget/bulk 自组 NDJSON；7.10 的 mget body 只认 docs/ids——`_source` 走 query 参数，analyze 不收 field/text 顶层参数——进 body，见 F11 D4 翻译表） |
| `_pg.py` | PostgreSQL 后端共享基础：asyncpg 惰性连接池（专职事件循环线程桥接同步调用）、schema 工具与 FilterExpr SQL 编译；`dsn` 支持 ConfigSource 晚绑定 |
| `_opengauss.py` | openGauss 原生 SQL 连接基础：外部安装的 psycopg2/libpq、每实例有界保留空闲连接的线程安全池（pool_timeout 默认30秒/0立即失败；建连不持借还锁）、事务与五维 Scope/JSONB 过滤；Scope 列经 `scope_value` 加 `#` 前缀落库，不依赖库的 SQL 兼容模式（A 兼容把 `''` 存为 NULL）；连接串晚绑定换池不关闭仍在使用的连接，批量写入先加锁预检再整体提交 |
| `_mysql_filter.py` | MySQL / MariaDB 全文检索的 Scope 与元数据过滤条件编译，按方言处理 JSON 标量、数值范围和数组成员 |
| `_mysql.py` | MySQL / MariaDB 共用的连接池、事务和五维 scope。连接配置使用 UTC、READ COMMITTED 和匹配行数；断连只重试只读操作。`health()` 每次探测绑定表必要列的读权限。KV 同键插入取得排他锁后决定冲突或复活。`update`、`compare_and_swap` 与 `compare_exchange` 在取得行锁后检查有效期。InnoDB 完整复合主键及各方言的 NO PAD 二进制排序规则（MySQL `utf8mb4_0900_bin`、MariaDB `utf8mb4_nopad_bin`）保证 scope 与 key 逐字符隔离。运行期晚绑定只放行同位置凭据轮换：主机、端口或库名变化一律拒绝，语句目标与分片物理身份去重都绑定构造期位置。**基座持有三个供 KV / 向量 / 全文共用的能力**：`_bound_table_ref`（表名含 `%` 时的 `%%` 转义）、`_validate_unique_indexes`（非主键唯一索引必须覆盖完整主键）、返回小写版本串的 `_validate_server`（方言子类据此判 `VECTOR` 等特性）；子类只调用、不各自重算，丢掉 KV 副本的向量 / 全文后端仍能装配。 |
| `kv_impl/` | KVStore 实现目录（memory / sqlite / redis / encrypted / postgres / mysql / mariadb / shard_routed，mysql 与 mariadb 共用 `mysql_kv.py` 实现）及共用的 `memory_list.py` 兼容逻辑；连接型后端支持 `kv_store.*` 晚绑定。`shard_routed_kv.py` 是分片 KV 数据面（归属协议读写路径、scan/list、模板展开、`ShardLocator` 实现、`moving` 语义与 `update` 打搬迁标记），`shard_admin.py` 是控制面（拓扑登记与退役、对账、维护窗口内的重新分区），`shard_placement.py` 定义归属记录 / 拓扑登记的数据形态与 key 约定（`moving` + 可选 `relocate_to` / `step` / `cleanup_from` / `failures` / `mark_digest` / `claim` / `claimed_at`，空值不序列化），`shard_relocation.py` 是搬迁状态机（`ShardRelocator`：复制 KV 与派生记录、切换归属、清理、回滚、遗留 `moving` 恢复）。`ShardRoutedKVStore` 把公开的控制面方法薄转发给 `ShardAdmin`，删除协议直接调用 `ShardAdmin` 的分步实现 |
| `vector_impl/` | VectorStore 实现目录（memory / milvus / pgvector / opengauss / mariadb / shard_routed）；`uri`/`dsn` 晚绑定；MariaDB 使用原生 VECTOR，在 Scope 与元数据过滤后精确计算 COSINE 或 L2；编译器直接接收 `VectorQuery` 已规范化的过滤树，建池校验预建表 `metadata` 的 JSON 约束；Milvus 原生 `upsert` 不预读，`insert`/`update` 恢复后按原一致性重做预检。运行期读写由 `_call_with_recovery` 统一处理，别名丢失重连、集合未载入原地重载。实际 `insert` 仅凭 `ConnectionNotExistException` 重试，探活只恢复别名丢失。Milvus 声明 `StoreCapability.BATCH_SEARCH` 实现 `search_batch` 按 `(filter_expr, top_k)` 分组及 128 分块走原生多向量 `client.search`（结果条数不匹配抛 `BackendError`）；openGauss 使用原生 DataVec HNSW（strict_order）或精确距离排序，不依赖 pgvector 扩展；`shard_routed_vector.py` 支持 shared / split 两种模式（`recall`、`BATCH_SEARCH`/`search_batch` 与 `upsert` 透传内层；`upsert` 先遍历全部分片，仅在涉及分片均不支持且无先序失败时透传 `NotImplementedError`，异构 split 或已有失败时对不支持分片按单分片回退 `get` + `update`/`insert`，不依赖输入顺序）；Milvus 搬迁复制使用强一致冲突预检，避免弱一致重试产生重复行 |
| `graph_impl/` | GraphStore 实现目录（memory / nano_graphrag / kv / neo4j / shard_routed）；`shard_routed_graph.py` 支持 shared（节点 `storage_shard` 标签、后端截断前过滤）与 split（每分片独立图、跨分片边丢弃）；`memory` / `nano_graphrag` / `neo4j` 声明 `SHARD_PREFILTER`，`kv`/`memory`/`neo4j` 声明条件投影能力（`project_edge`/`unproject_edge`），`neo4j` 驱动惰性导入、连接参数 `graph_store.<field>` 晚绑定；nano / Neo4j / KV 图声明 `resource_descriptor()`，split 同名物理资源装配期拒绝。两种模式写入缺归属抛 `MissingShardPlacementError`、命中 `moving` 的写入与删除抛 `RelocationInProgressError`；遍历可经过任意节点，只在收集结果时按标签过滤（三后端同一语义）。`seed_ids` 的 `extensions` 只在带 `shards` 时传入，兼容旧签名插件。证据图只能用普通后端，`shard_routed` 不声明有向邻接/条件投影，构建期拒绝 |
| `fulltext_impl/` | FulltextStore 实现目录（memory / elasticsearch / mysql / mariadb / opengauss / shard_routed）；`hosts`/`dsn` 晚绑定；elasticsearch 后端经 `_es_client` 按 `api_style` 走 8.x 官方或 7.x 适配（7.10.x 兼容，F11）双路径，物理 `_id` 超 512 字节时改用 `v2/h:<sha256>` 摘要且逻辑 ID 从 `_source.logical_id` 取（`record_ids_for_units` 也拉该字段），`search` / `recall` 共用查询执行并按需裁剪 `_source`（`search` 与不取 metadata 的 `recall` 仅拉 `logical_id`，取 metadata 的 `recall` 仅拉 `logical_id` + `metadata` 并按 `_to_document` 同口径拍平嵌套命名空间，`update` 查缺 `mget` 传 `source=False`），避免回退 `get` 重复拉取正文；`mysql_fulltext.py` 共用 MySQL/MariaDB 连接基座，预分词入 `tokens_text` 并使用单列 InnoDB FULLTEXT。数据库在候选截断前按 Scope 和元数据过滤，应用按文档词重叠重排。建池校验正文列 `text` 为 `LONGTEXT NOT NULL`、正文和词列的 utf8mb4 字符集、词列容量及服务端词长上下限，MariaDB 要求 `metadata` 使用 utf8mb4，并从目标表 DDL 校验 JSON 约束；openGauss 用单字段原生 BM25(content)，search/recall 共用安全 SQL 路径，recall 在同条 SELECT 按需回带完整 metadata；建池时发现并缓存 BM25 索引名，每次检索以 EXPLAIN 校验有序 BM25 索引计划（索引名不在缓存时重查一次目录），拒绝普通扫描独立评分；`shard_routed_fulltext.py` 支持 shared / split 两种模式，recall 沿用基类默认回退 |
| `fusion_impl/` | FusionStore 实现目录（memory / milvus_graph）；`uri`/`working_dir` 晚绑定 |
| `fs_impl/` | FSStore 实现目录（memory / local / encrypted）；local 的 `root` 晚绑定；encrypted_fs_store.py 用稳定 object_id 绑定 AAD、有界读写并声明 StoreSecurity |
| `entity_impl/` | EntityStore 实现目录（elasticsearch / memory / shard_routed / legacy）；elasticsearch 同经 `_es_client` 版本路由（`api_style`，7.10.x 兼容，F11）；命名空间中已声明实例经 manager 全量聚合为 ENTITY 端口，消费方按端口名选择；`hosts` / 兼容 `endpoint` 未配时 builder 返 None → 无 ENTITY 能力（增强层装配期降级，不报错）；地址在构造期固定；`elasticsearch_entity_store.py` 声明 `supports_semantic_search=False`（hash-only），写入保持 `refresh="wait_for"` 强可见，支持可配置正时长 `refresh_interval`（默认 `None` 沿用 ES `1s`）与 `number_of_replicas=0`。`in_memory_entity_store.py` 提供契约测试与无外部服务部署用的内存实现；`shard_routed_entity.py` 是 F09 shared / split 包装层（逻辑 id + `{id}@{shard}` 物理文档），仅在内层声明完整枚举能力时声明 `SHARD_RELOCATABLE`，`supports_semantic_search` 按全部分片 `all(...)` 全局交集聚合，且在为 `False` 时于 `search()` 入口统一抛 `UnsupportedCapabilityError`（不因 `shards` 收窄局部放行，满足 S09 §6）；`legacy_entity_store_adapter.py` 过渡旧 `space_id` 签名（声明非原子，分片包装层拒绝） |
| `store_manager_impl/` | 管理面实现目录；`CompositeStoreManager` 以 `composite` target 自注册。双入口：`__init__` 收已构造的 Store 实例（手工/测试），`from_config` 从配置内部构造九类 Store 与全部命名数据面（装配路径，`_build` 即其一行封装）。含 `_AuthorizedStoreProxy` + ENTITY 专用的 `_AuthorizedEntityStoreProxy` 授权代理、九类端口全量聚合、分片装配校验 `_validate_shard_support`、拓扑登记 `_register_shard_topology`、定位器装配期绑定 `_bind_shard_locators`、连接预算汇总 `_validate_connection_budget`、`_build_domain_stores`（`domain_stores` 段逐套装配，`default` 必建且是命名实例的 overlay base）。**manager 段 params 不承载数据面配置**：端口来自命名空间聚合，数据面参数全在 `domain_stores.<name>` |
| `domain_store_impl/` | 数据面实现目录；`CompositeDomainStore`（`recallers` property + `bind_recallers` 手工接线口 + `for_manager(manager, config)` 供 manager 装配期直接构造——profile 派生、召回路组装与绑定一次完成；真源 KV 端口名由装配期指名，非硬编码 default）、`_assemble_recallers`（F06 内收设计）与**召回路全家**：契约 `recaller.py`（`Recaller` + `RecallerProducer`，`TOP_NAME=recaller`）+ 实现 `keyword_recaller.py` / `vector_recaller.py` / `graph_recaller.py` + 共用的 `unit_aggregation.py`（chunk→unit MaxP 归并）。Recaller 是数据面内部件而非检索层算子，不继承 `RetrievalOperator`（F07） |
| `markdown.py` / `shadow.py` | 文档视图与机器真源接口及 Producer；local Markdown 与 SQLite shadow 可选装配并成对声明 `PROJECT_SHARED_MEMORY`，装配器仅在两端都声明且文档写入开启时开放项目共享写入与召回。群体长期文档及项目日记的可逆目录映射在 `markdown_impl/_md_path.py` |
| `shadow_impl/sqlite_shadow_index.py` | SQLite 文档影子索引，保存记忆类别与 Markdown 相对路径。实际连接和只读探测共用 `resolve_shadow_db_path`，显式数据库路径优先于 Markdown 根目录派生路径 |
| `sync_gate.py` | 同进程根目录与索引资源锁、资源写窗口计数；完整文档修改/补偿与对账共用，独立资源可并行 |
| `watchdog.py` / `watchdog_impl/` | 文件监听公共生命周期；LocalWatchdog 停止准入后通过线程条件等待已进入 shadow 的工作，排队旧代不再访问依赖；不等待调用方 loop 恢复协程 |
| `bootstrap.py` | 统一触发普通 Store、独立 PrivacyStore、watchdog 与 Storage 实现注册 |

## 统一 CRUD 动词

| 动词 | 含义 |
|------|------|
| `insert` | 增：新建记录（id 已存在时抛 ConflictError） |
| `delete` | 删：按 id 删除（幂等） |
| `update` | 改：修改已有记录（id 不存在时抛 NotFoundError） |
| `get` | 查：按 id 点查（点查单条不存在时抛 NotFoundError；批量查缺失的 id 省略） |

检索型存储额外提供 `search` 查询；kv 提供 MemoryUnit 专用 `list` 和通用 `mget` /
`exists` / `scan` / `scopes`；fs 提供 `stat`。

`_privacy_kv.py` 提供可选 PrivacyKVStore，由 KvProducer 包装逻辑 KV 边界，覆盖
`/memory/` 和 `/messages/` 的直接写入与删除；其他系统记录原样传递。嵌套加密端口只在
本次受控写入内跳过重复保护，底层 security 能力原样转发。片段密文不存到这些 KV 端口，
关联失效时保留的本体只能是脱敏内容；原始消息淘汰不删除仍被正式记忆拥有的片段引用。
写入通过隐私能力的 write 提交，异常后按真源回读恢复存续版本；旧关联的密文恢复引用
保留至结果确认。真源删除成功后才 discard，失败不提前撤销，索引层不重复维护关联。

## 行为铁律

- SQLite 影子索引通过 `vector_index_probe` 返回只读探测函数，复用写入侧路径解析。
  查询遇到并发提交时短暂等待，超时报告未知。
  仅在确认文件或向量表不存在时报告空索引。文件缺失时须确认最近的已存在祖先是目录，
  父路径为普通文件、链接悬空、路径无法核实或数据库读取失败时报告未知。

- 本地 Markdown 按 `memory_class` 选文件。仅可信的个人文档日志导入使用 `t_message` 的日历日期，缺失时回落写入日，不从正文、`source_key` 或 `t_event` 推测日志路径。

记忆巩固的提交回调在两条真源记录写入后执行。KV 路径先通知已提交结果，再刷新索引，刷新失败时保留修复记录供下轮续跑。

- **向量 split 搬迁重试**：比较源与目标记录时保留 metadata 的 JSON 类型，例如布尔值与数字不能互认。

`DomainStore.edit_shared_profile` 是独立可选契约，默认抛能力不支持错误；
CompositeDomainStore 将其委托到 USER.md 的授权集合编辑，普通插件的
`edit_md_file` 签名保持不变。

`_supersede_shadow_for_md` 按正文哈希选有效代表继承元数据，并逐条更新待失效副本；
USER.md 旧块写入 `md_edit_superseded=true`；仅显式传入 API 授权的 `profile_scopes` 时，
才收集同 org/space/user/session 的其他 agent 副本，由影子索引单事务统一失效。`read_md_file` 在组装结果时检查生命周期。
文件读改的可见性与副本失效契约见 S02 的 `read_md_file` / `edit_md_file`。
普通文件读改通过 `MarkdownStore.resolve_md_path` 校验文件名、项目和团队均为单个路径分量。
`edit_md_file` 在文档写锁内、修改 Markdown 前通过 `edited_block_hashes` 定位受影响块，
以影子索引核验有效及归档副本全部属于目标 Scope 或显式授权的画像集合。
标题和块间分隔符同样参与检查；未登记正文及跨授权范围的同正文副本拒绝编辑。


- 画像读写与增量输入都经过 DomainStore 统一授权。影子索引声明增量能力后才装配画像；新增记忆和正文更正进入后续窗口，来源按用户范围归集，不按项目名或共享标记预筛项目和团队记忆，排除明确属于其他作者的条目。长期摘要正文与来源校验信息分别保存在 Markdown 和影子库，读取时复核条目。
- 隐私保护文档模式下，Dreaming 整文档的正文单独保护，保留游标和来源证明，巩固改写受保护正文时通过脱敏提交路径。
- 默认本地用户的 Dreaming 画像存放于文档根下的 `memory/dreaming/user_profile.md`。其他用户范围通过摘要使用各自的子目录。看门狗跳过当前和旧版画像路径，画像正文及其游标由画像流程共同维护。

- **显式维护能力**：内置 KV 通过公开 migration_identity、原子 compare_exchange 和声明过的有界 migration_records 迭代支持受控维护，不回退全量 scan。内存 KV 的读写、枚举和 CAS 在实例方法内持有同一把锁，过期清理也在锁内；SQLite 的 insert、update 和 CAS 在取得实例锁和数据库写锁后检查状态与到期时间；update 对缺失或已过期的键抛 NotFoundError，等待写锁的续租请求不能复活过期记录。EncryptedKV 的扫描/迁移能力不用于正常读取，保留到期语义且不复活扫描后消失的记录。缺少可靠枚举/CAS 时明确不支持。

- **统一静态加密准入**：`StoreManagerProducer.resolve` 在开关开启时验证完整
  encryption_inventory，清单与公开端口须为同一对象。Composite manager 通过 Producer
  配置保护全部 KV/FS，并按公开 binding 复用 raw 别名；包装依赖注入与回填均显式绑定
  当前 AssemblyContext，独立装配不得串用 provider 或 raw Store。部署保护按插件
  at_rest_locations 声明验证，SQLite 内存位置仅免证明，不免位置固定。

0. **metadata 索引保留逻辑路径**：索引记录区分 `system_metadata.<key>` 与
   `user_metadata.<key>`；各后端可用完整 JSON key 或对象层级实现，但 FilterExpr 语义必须一致。

1. **scope 原生隔离**  
   `scope: Scope` 为每个 Store 方法的显式第一入参，物理约束在该 scope 内。写入按 scope 落库，检索/点查/删除绝不跨 scope 返回或影响。`org/space/user/agent/session` 五段 scope 必须参与命名空间或过滤；空 `space` 只匹配空 space 兼容域。隔离必须在存储层强制，上层不依赖调用纪律。
   **文档影子索引（F08）已同构落地**：`memory_unit` 表加 org/space/user/agent/session 五列，点查（`DomainStore.get` / `get_units(..., relax_session=False)`）、`find_unit_ids_by_content_hash` 与 `list_units` 仍维持严格五段等值隔离；召回（`search_fulltext` / `search_vector`）与检索物化回读（`DomainStore.get_for_recall` → `get_units(..., relax_session=True)`）默认维持严格四段等值（`org`/`space`/`user`/`agent`，仅放宽 `session`），**仅非空 `space` 且完整 `KERNEL_COORD_KEYS`（`user`/`agent`/`session`）全空的纯空间 Scope**按硬分区维（`org`/`space`）放宽主体维；`DocumentShadowIndex.supports_strict_scope` 声明严格五维召回能力（默认 `False`，`SqliteDocumentShadowIndex` 覆写为 `True`），写入去重（`ShadowDedup`）在装配期校验该能力并传 `strict_scope=True` 走完整五段等值与向量预过滤，并与 project（收窄维 `IN ['', value]`）隔离正交。`list_units_by_md`（看门狗跨 scope 诊断）/`delete_units`（幂等按 unit_id）例外不限 scope。
   显式 `unit_id` / `id` 候选过滤与可空 `system_metadata.message_role`、`system_metadata.is_credential`（真值归一为 `"true"`，仅编译 `EQ`/`NE`/`IN`/`NOT_IN`，`NE`/`NOT_IN` 补 `IS NULL OR`，纳入向量预过滤）由 SQLite 编译器下推；`_index_ops.index_metadata` 写入投影、内存过滤（`in_memory_fusion_store`）与远端后端 `Milvus`（`NE`/`NOT_IN` 显式并入 `not exists`，空 `IN`/`NOT_IN` 编译为恒假/恒真）、`Elasticsearch`、`PostgreSQL`、`openGauss` 统一按 `memory_filter` 归一口径编译 `is_credential`。文档编辑 `edit_md_file` 改写正文块对齐替代时清除 `message_role`（F16），跨块不对齐退化兜底新建块与 `LocalWatchdog._sync_one` 块替换重建均在任一被替换旧块为凭据（或看门狗无法查回旧块确认分类）时保守继承 `is_credential="true"`（纯追加不误标）。全文召回在 LIMIT 前过滤；向量的 ID、类别与团队约束通常先筛选系统谓词和 Scope，再计算 L2 距离并截断。`_requires_vector_prefilter` 仅豁免单独或 AND 中的 `memory_class != team_memory` 与 `is_credential != true`（含真值变体）；无其他此类约束时走 KNN 四倍过采样后 SQL 过滤，不补取。OR/NOT 保留原路径。
   **ENTITY 端口（F09 起）**：`EntityStore` 方法首参同样是 `scope: Scope`；后端内部用 `space_id_from_scope(scope)` 计算 routing，`EntityStoreFilters` 的 `actor_id` / `assistant_id` / `session_id` 仍是显式过滤维度。授权代理 `_AuthorizedEntityStoreProxy` 直接用真实 Scope 判定，不再做有损近似。旧签名实现经 `LegacyEntityStoreAdapter` 过渡一个发布周期。

2. **记录 id 在 scope 内唯一**
   `insert` 冲突 / `update` 缺失按 `(scope, id)` 判定。同一 id 在不同 scope 下物理隔离（kv/fs 通过五段命名空间，检索型 Store 可用 scope+id 物理主键和 scope 字段）。

3. **scope 不在记录结构体里**  
   `VectorRecord` / `Document` / `Node` / `FusionRecord` 等结构体不含 `scope` 字段（scope 是方法入参，不混进记录/查询结构体，也不编进 `metadata` / `filters`）。

4. **kv/fs 对 key/路径做命名空间隔离**  
   同一逻辑 key 在不同 scope 下是相互隔离的不同物理键。`KVStore.scan(scope, prefix)` 物理约束在该 scope 内，不跨 scope。
   Redis 的普通扫描与迁移扫描共用 `_escape_redis_glob`，将完整 Scope 命名空间及 key 前缀按字面转义；普通扫描在 `MGET` 前校验完整字面前缀，禁止读取不匹配的 key。
   原始记录有界前缀扫描 `scan_prefix` 由 SQLite、内存实现，PrivacyKVStore 只转发。不能用全量 `scan` 后截断替代。

5. **KV list 先过滤再分页**
   `KVStore.list` 只查询 `/memory/` MemoryUnit；在完整 Scope 内依次执行
   `memory_types AND filters`、精确计数、稳定排序和分页。`count` 不受 offset/limit 影响。
   `CompositeDomainStore.list` 在文档模式下只读取 `shadow.list_units`，不合并 KV；
   即使同时装配 KV 端口，记忆列表、点读与文档更新/删除仍使用同一文档真源。

   非文档检索物化由 `get_for_recall` / `recall_and_get` / `retrieve` 共用
   `KVStore.mget_for_recall`，按 `scope_dims` 与检索型索引同口径读取候选键；
   普通 `get` / `mget` / `list` 仍严格匹配五维。默认兼容实现先筛命名空间再按候选键
   精确点读，PostgreSQL 下推 Scope、键集合与 TTL，不全表扫描正文。
   回读保留实际 Scope，EncryptedKV 用实际 Scope 解密，PrivacyKV 转发同一读取路径；
   数据面核验存储归属及 ID，多 Scope 同 ID 的歧义候选省略，不任取一份正文。
   该路径保留请求 Scope 的 GET 授权，授权代理注入同一 access 的实际归属校验，
   实际 Scope 授权成功后才读取或解密正文，拒绝须抛权限错误；不要求全局 ADMIN。
   PostgreSQL 先读取候选坐标，再按已获准的完整 Scope 精确取值，禁止重新展开 Scope。
   非文档 `get_in_shards` 按定位时的完整 Scope 精确回读，其他会话未选分片的同 ID
   不参与该次点查；文档模式保持已有影子索引回读语义。

6. **检索型 Store 的 search 物理约束在 scope 内**
   `FulltextStore.search(scope, query)` / `VectorStore.search(scope, query)` / `GraphStore.search(scope, query)` 绝不跨 scope 返回。

7. **后端不可用统一抛 BackendError**
   连接失败/超时/服务不可用等非预期失败统一抛 `BackendError`（不抛泛化的 Exception）。

8. **加密 Store 只做装饰，不做算法**
   `encrypted` KV target 必须显式包装一个 raw KVStore，并调用
   `common.security.cryptography` 的 `CryptographyProvider` 做 value 加解密
   （旧 `SecurityProvider` 只保留一个发布周期的兼容导出）；`list` 必须在解密后执行
   MemoryUnit 过滤，不能把过滤下推到密文 raw KV。真实加密算法不放在 storage 层。

   EncryptedPrivacyStore 同样通过 CryptographyProvider 加密，不自行实现算法。
   PrivacyStore 的 stage_fragment 产生未落盘的不透明受保护引用，reference 和路由
   搬运不解密；get/search 只解密关联清单，get_fragment 仅供人类认证查看、
   受信任的 Agent 授权读取及执行器按已验证的片段授权读取原值。insert/update 原子更新清单及引用，checkpoint/reconcile/confirm
   维护外部真源提交期间的密文恢复状态；事务只覆盖私有后端。SQLite 表及原加密上下文
   保持兼容，显式未保护的 PrivacyStore 不允许接入隐私能力。KVPrivacyStore 使用
   `/privacy/state/v1` 单键 CAS，原子发布完整 Scope 的片段、清单和恢复引用；嵌套
   事务支持保存点，冲突拒绝覆盖，状态大小有界。memory/sqlite/redis/postgres 提供
   原生 CAS；第三方默认不支持，不以 get/update 模拟。私有 KV 递归内联构造，
   禁止引用公开具名端口并跳过业务隐私包装；连接不受业务 ConfigSource 晚绑定。

   PR1-1 的 `globals.storage_encryption_enabled` 在标准装配时统一保护全部具名 KV/FS。
   两类 raw 端口与显式 wrapper 全部构造后再包装并更新 Producer 缓存，禁止递归双包、
   拆分共享内存后端或给同 raw 换一把钥匙。核心不得识别具体包装类或读取插件私有字段；
   自动包装通过配置选择 Producer target，依赖由公开 encryption_binding 校验。
   公共 resolve 检查所有 manager 插件的完整保护清单，缺失/未保护时拒绝。
   各索引插件自注册 at_rest_locations，无检查器或未知状态拒绝，禁止按 target 名豁免。
   Markdown 与影子 SQLite 启用统一加密时须显式 root/db_path，由卷保护；SQLite :memory:
   只免部署证明，db_path 仍声明并固定，禁止 ConfigSource 初始覆盖或运行时切盘（S08）。
   开关关闭时保留已有显式 encrypted 配置。
   FS inner 必须提供稳定 object_id；插入 key、返回 ref、别名和 update 指向同一标识。
   FS 写入在落盘前同时检查明文和生成密文上限，读取不依赖 stat 作为唯一边界。
   索引静态加密归部署卷/后端，装配时核查绑定位置的运营方声明，不改 search 算法。

9. **过滤保持 metadata 形态语义**
   `EQ` / `IN` 的正向匹配只命中标量，`CONTAINS` 只命中数组成员；`NE` / `NOT_IN`
   分别是前两者的逻辑否定；范围算子只作用于标量。后端原生字段若不区分单值与数组，
   必须写入内部派生标记恢复该语义，不得把 `EQ` 与 `CONTAINS` 编译成无差别查询，
   也不得让数组字段被范围谓词按「任一成员命中」选中。

10. **SSL 开启后不得静默降级**
   `ssl_verify=true` 意味着实际必须校验服务端证书。缺 `ssl_ca_cert`、连接串仍为明文
   scheme、或连接串自带会覆盖本设置的 TLS 参数，一律在**装配阶段**报错，不得放行到
   运行期——调用方以为受保护而实际未校验，比明文更危险。
   MySQL / MariaDB 的 `mget` 只做五维精确读取；跨会话召回走 `mget_for_recall`
   （按 `scope_dims` 下推，先授权 owner 再取明文）。owner 按批发现后先合并去重：
   同一个 owner 只授权一次、回读一次，结果里每个 `(Scope, key)` 只出现一次。
   `mget_partial` 一次查询只读未过期行，`ConditionalKV.read_many` 仍读取物理行；
   两者的 `IN` 列表都按 1000 个键分批，参数个数不随调用方批量线性增长。
   MariaDB 向量沿用 pgvector 的命中接口；split 装配比较 MariaDB 的有效 metric_type（默认 COSINE）。
   MySQL / MariaDB 会话在建连时钉 `READ COMMITTED`（与 PostgreSQL 同口径）：条件写对不存在
   的行加锁不取间隙锁。`compare_and_swap_many` 对第一轮确认缺席的键必须走纯 `INSERT`，
   并发插入由唯一键冲突兜底为 `False`；不得用 `ON DUPLICATE KEY UPDATE`——它对重复键
   不报错而是改写，两个写入者都会成功。
   后台摄入预算 `kv_call_timeout` 在 MySQL / MariaDB 事务入口折算成绝对期限，
   同时收紧取连接槽位、`innodb_lock_wait_timeout` 与套接字收发等待（取 `min` 不放宽
   部署方配置），退出前复原驱动配置；复原不了的连接关闭，不带着收紧的会话变量回池。
   MySQL / MariaDB KV 在装配时拒绝只填 CA 的配置，开启校验时由驱动在认证前强制 TLS。
   **单值物理上限必须显式声明**：受限后端覆写 `KVStore.max_value_bytes`，按容量规划的上层
   （隐私状态 `max_state_bytes`）在装配期据此校验，不得留到首次大写入才由后端拒绝。
   包装层按最紧的底层上限收窄——加密层扣除 ENC1 信封预留，分片路由取各物理存储最小值。

11. **Storage capability 是端口能力的唯一事实来源**
   capability 只包含 KV/VECTOR/FULLTEXT/GRAPH/FUSION/FS/ENTITY/MARKDOWN/DOCUMENT_SHADOW。
   **capability 与 `has_*()` 同源于端口表**：某类存储只要有任一端口可用即拥有该 capability，
   二者不会分叉（此前 capability 由「default 端口是否存在」推导而 `has_*()` 查端口表，
   只声明具名端口时会出现「capabilities() 说没有、has_xxx(name) 说有」的矛盾）。
   未声明端口直接访问时抛 `UnsupportedStorageCapabilityError`。

12. **统一授权覆盖领域接口和暴露端口**
   Storage 顶层操作与 `storage.vector.get()` 等端口调用先经 `StorageSecurity`；默认
   `AllowAllStorageSecurity` 允许省略 access。各 Store 同时暴露自身 `security`，未启用数据
   保护时返回 passthrough，`EncryptedKVStore` 明确声明已启用。
   KeywordRecaller 优先经受管全文端口 recall 取完整 metadata，只有 NotImplementedError
   才回退 search/get；两条路径保持 unit_id MaxP 与 entities 实体扩展，真实后端/授权错误
   不触发回退。recall 沿用通用代理的 SEARCH 映射，不获取 raw Store 绕过授权。

   **ENTITY 端口的 action 映射**（`_AuthorizedEntityStoreProxy`，与通用 proxy 分开实现）：
   `find_by_entity_text_hash` / `find_by_linked_memory_id` → `SEARCH`（不归 GET——既有
   GET 是「按 id 点查/枚举」，把反向索引的批量反查归进去会让只授读的身份获得全库反查
   能力）；`execute_operations` → 按 batch 内 op 类型派生动作集逐个授权
   （`INSERT`→ADD、`LINK`/`UNLINK`/`UNLINK_UPDATE`→UPDATE、
   `DELETE_IF_EMPTY`/`DELETE`→DELETE；空 batch 零授权），不归 ADMIN 也不用固定并集；
   `ensure_index` → `ADMIN`（DDL）。**Scope 取自首参真实 Scope**（F09 起），
   不再由 `space_id` 反推，也不再有 lossy 近似。

13. **已声明端口一律参与 health 聚合**
   增强层的降级发生在**装配期**（builder 返 None → 无该 capability → 消费方跳过），不在
   探活期。端口一旦声明且构造成功，后端不可达就应让 `manager.health()` 报错——不给任何
   capability 开健康豁免。推论：端口表的值必须非 None（`_collect_ports` 过滤 builder 返回的
   None，手工构造入口由 `_as_ports` 过滤）。ENTITY 端口纳管的完整决策见
   [F07 D 组](../../docs/features/storage/F07-storage-manager-domain-store-split.md)。

### 逻辑分片（F09）

- **KV 是归属唯一事实来源**：只有 `ShardRoutedKVStore.insert` 用 `ShardResolver` 求值；
  向量 / 全文 / 实体包装层经 `ShardLocator` 跟随，不按记录 metadata 自行判定。`update`
  读取 `active` 归属后原地写，粘性归属；`get`/`exists`/`mget` 只读生效分片（`active`；
  D16 的 `moving` 期间为源分片）。
- **归属协议**：归属记录状态 `pending`/`active`/`cleaning`（F09 D16 另加 `moving`）+ 操作 token + 存储侧时间；
  数据只用原子创建写入，删除先占位再删数据、最后按 token 删归属；超期 `pending` 由
  `reconcile()` 在线清理，遗留 `cleaning` 只在 `include_cleaning=True`（维护窗口）清理。
- **保留前缀** `/__shard_placement/`：外部 `insert/update/delete/get/exists/compare_and_swap/remaining_ttl` 一律
  `ValidationError`；`scan`/`list`/`scopes` 不暴露控制记录。
- **透传键协调**：分片 KV 的共享记录能力、CAS、TTL 查询与协调绑定由 passthrough 提供。
  `/memory/` 沿用分片归属协议，通用 CAS 拒绝写入此前缀。
- **加密分层**：`encrypted` 只包物理分片表 / passthrough / 归属存储，不再包
  `shard_routed` 包装层；`protect_ports` 跳过 `SHARD_ROUTED` 端口，并把受保护的具名依赖
  回绑进包装层（`rebind_dependencies`），避免二次加密与绕过保护。
- **`extensions["shards"]`**：KV/向量/全文/实体通道支持；`[]`/`None`/未知分片报
  `ValidationError`；启用的通道不支持时报错，不静默退回全量。真源校验收窄的最终保证在
  `CompositeDomainStore` / `DomainStore.get_in_shards`，包装层的分片过滤只是性能路径。
- **能力声明**：`StoreCapability` 由 `BaseStore.capabilities()` 返回，装配期固定；缺失
  `CONDITIONAL_KV` 的归属存储、缺 `ATOMIC_UNLINK`（+ shared 的 `GROUPED_LINKS`）的实体内层
  均在启动期拒绝。
- **归属存储只能是声明 `CONDITIONAL_KV` 的后端**：PG / Redis / MySQL / MariaDB / 内存（含各自被
  `encrypted` 包装后的实例）。SQLite 等没有条件 KV 的后端只能用于单机测试，配成
  `placement_store` 时装配期直接拒绝并说明支持范围，不拖到运行期。
- **连接预算**：每个物理 Store 各持一个池，分片数直接放大总连接数。`BaseStore`
  用 `connection_budget()`（PG 返回 `pool_max_size`）自报上限、`connection_dependencies()`
  暴露内联子依赖；装配期按对象身份去重汇总，超过 `globals.storage_connection_budget`
  即拒绝启动。不暴露上限的后端（ES / Milvus / Redis 客户端池）不参与累加。
- **Redis 部署形态**：后端用 `redis.Redis` 单节点客户端，**只支持单机 / 主从，不支持
  Redis Cluster**（Cluster 需要 `redis.RedisCluster` 客户端 + 真实集群集成测试，未实现）。
  `read_many` 逐 key `GET`（pipeline）而不是 `MGET`，只是命令层面不引入跨 slot 约束，
  不代表集群可用；条件替换在 Redis 6 及以上使用 `KEEPTTL` 保留原到期点。旧版 Lua 后端沿用 `PTTL` + `PX`，其相对期限存在毫秒级计时误差。
- **Redis 无 Lua 模式**：Redis KV 的条件写、摄入续租及有界迁移读取遵循 [S06](../../docs/specs/S06-storage.md)。
  每次操作固定使用同一客户端，涵盖脚本尝试、回退与重试。显式关闭脚本时使用 WATCH 事务。Lua 条件写和 SET NX 创建只在独占连接上禁用重放，归还前恢复驱动重试策略。单键条件替换保留绝对有效期，批量条件写监视全部键并用一条 MSET 提交永久值。比较不匹配、后端故障和重试耗尽须按各自契约处理。
- **共享索引的分片标签**：`STORAGE_SHARD_FIELD` 是 `system_metadata.storage_shard`
  （走既有 metadata 命名空间与各后端的 metadata 过滤路径），因此 common 层不需要
  为 storage 增加内置字段。
- **物理标识与拓扑登记**：后端用 `resource_descriptor()` 声明不含凭据的稳定身份
  （PG / pgvector `host:port/db/schema/table`、Redis `host:port/db`、ES `hosts/index`、
  SQLite 文件路径、Milvus `uri`）；`:memory:` / 进程内后端返回 `None`。装配期 `_register_shard_topology` 合并各 `shard_routed` 端口的 `shard_descriptors()`
  并登记，登记键为 `{capability}:{port_name}`（向量三层互不覆盖）；同名分片标识变化即启动失败，
  已登记分片不在配置中也拒绝启动；KV 只声明部分分片标识视为装配错误。
- **派生索引记录 id 绑定 unit_id**：向量 / 全文包装层写入前用 `unit_id_from_metadata`
  校验记录 id 等于 `metadata.unit_id` 或以 `unit_id` + `-` / `:` 开头，否则拒绝该记录；
  写入路径不到其它分片删除同 id 记录（避免暂停后恢复的旧任务误删新分片的有效索引）。
- **对账范围**：`reconcile()` 只清理超期 `pending` 与无主数据（无任何归属的分片数据）；
  归属指向别的分片的数据是错放副本，对账跳过，派生索引中分片不一致的残留同样不在范围内，
  都只在维护窗口人工处理。首次分区与 `--repartition` 默认只搬 KV，之后必须 `--rebuild-indexes`；
  开启 `relocate_on_update` 后 `--repartition` 复用搬迁组件，派生索引随 KV 一起搬。
- **资源所有权**：包装层持有自己内联构建的分片表 / 归属存储，`close()` 关闭这些内联实例一次
  （重复调用安全），不关闭借用的具名实例。`StoreManager` 没有 `close()`，`runtime.close()`
  目前不会触达存储端口（F09 已知遗留），不要假设包装层会在运行时关闭时被调用。
- **自动搬迁（D16）**：`relocate_on_update` 默认关闭；关闭时 `update` 不读旧值、不写标记，
  归属记录字节与旧版本一致。开启后 `update` 写入成功才求值 `resolve_on_update`（显式分片键
  被删除不搬、目标为 `retiring` 不搬），条件替换失败只记日志、不影响 update 本身。`moving`
  期间 `get` / `exists` / `mget` / `scan` / `list` 读源分片，`update` / `delete` 抛
  `RelocationInProgressError`（`ConflictError` 子类，HTTP 409），派生写入对
  `ShardLocation.moving` 中的 id 拒绝该条。搬迁每一步先持久化 `step`；派生端口
  `relocate_unit` 只复制 / 追加、不删不改源（共享索引只写过渡标签 `storage_shard_next`，
  分片过滤按标签或过渡标签放行；实体先追加目标关联 / 分组），`cleanup_unit` 只清指定分片且
  幂等（共享索引此时才改标签、实体按分组 `UNLINK` 源关联），批量结果 `failed_ids` 非空即抛
  `BackendError`。在线 `relocate_pending` 不接管遗留
  `moving`，`recover_stale=True` 只在维护窗口使用；`cleanup_from` 的清理在线可重试。
  加固约束：`relocate_pending` 只扫描待搬迁索引 `/__shard_placement/relocation/<id>`（先写索引再写标记，
  索引过期且记录无工作才按值条件删除；对账 / 退役校验经 `is_control_suffix` 跳过该子前缀）；
  `update` 写后复核归属，换主即抛 `RelocationInProgressError`，搬迁切换前复核源数据未被改写；
  回滚累计 `failures`，达到 `relocate_max_failures` 清除标记；`min_age` 缺省 `relocate_min_age`（30 秒）；
  后端 `record_ids_for_units` 必须读全（ES 先 refresh 并分页、Milvus 强一致、触顶报错不截断）；
  开关打开时 `repartition_unit` 走同一状态机。默认 `SUPERSEDE` 的 update 是一次新 `insert`，不经搬迁。
  并发约束：打标记同时写入正文摘要 `mark_digest`，搬迁开始后不一致即按当前真源重新裁决；切换时
  领取清理权 `claim`，只有持有者能清除 `cleanup_from`，`claim` 存在期间 delete 抛
  `RelocationInProgressError`、新搬迁不开始；打标记与清理各自只改自己的字段；待搬迁索引只按
  本轮读到的值条件删除。装配期派生端口按 `locator_name()` 绑定到所跟随的分片 KV（按对象去重），
  未开启搬迁的 KV 不绑定。
  关联图与其他派生端口一样绑定到所跟随的 KV：shared 只改节点过渡标签，split 复制节点后清理源节点及关联边。

## 与其他子目录的边界

**本模块管**：
- 可配置真源（KVStore）
- 多后端索引存储（Vector/Fulltext/Graph/Fusion/Entity）
- 文件系统存储（FSStore）
- MemoryUnit 领域 CRUD/list、原文读写、能力发现和底层 Store 端口统一暴露
- Storage 数据面授权与 Store 数据保护能力边界
- 统一 CRUD 动词
- scope 原生隔离

**不管**：
- grant/revoke、授权策略生命周期与业务权限模型
- 检索编排（归 `retrieval`）
- 索引构建逻辑（归 `construction`）
- 具体后端选型决策（由装配层配置）

## 本地约束

- 文档 add/update/delete/edit 及 LocalWatchdog 对账必须先获取 `document_operation` 资源锁再读取旧状态，补偿结束后才释放；锁范围内不得跨 await。资源锁先于各存储实例锁，根目录与 shadow.write_lock_key 分别登记并按稳定顺序获取，不以 Scope 或项目作为锁键。关闭后排队的看门狗任务在取得锁后须复查代次。

- LocalWatchdog 在删除前读取同文件最近的非空组织归属，单块替换优先继承原条目。
  普通文档缺少 org、对账失败后首次恢复、无主正文消失或与 active 重叠的副本不足时，只把未知正文的路径和
  hash 记入 `watchdog_unowned_block`。保留仍在磁盘上的无主 hash，即使同正文已显式写入。
  文件名枚举包含只有无主块的文件。启动清理在文档锁内原子迁移旧空归属看门狗行。
  全局失败时暂停事件同步并报告不健康。单文件失败不阻断其他文件。失败范围持久化到
  shadow，无法保存时启动失败。恢复时禁止将未核验正文交给新身份或自动接管为隐私快照。
  Windows 上按文件查询记忆、匹配无主摘要、事件防抖和停机巡检共用 `watchdog_path_key`。
  群体日记的日期扩展名按平台大小写规则识别，保留项目键和文件名的原始拼写。
  删除事件在文档锁内复核文件是否已重建。
  同一文件只枚举一次，优先使用记忆条目中的原始路径。磁盘路径保留实际拼写。
  Windows 补登只在项目名等价时沿用原条目或同 Scope 最新记录的项目拼写。
  POSIX 上记忆条目按 `md_filename` 精确查询。
- `swarm_migration.py` 只在专属升级的离线副本中处理历史文档、索引和团队成员。复用 Markdown 解析和影子索引写入，禁止推理重写。已有团队成员资格及离开状态优先。
- SQLite shadow 分批删除记忆和对应的全文、向量投影，所有批次由调用方统一提交或回滚。
  关闭向量召回时仍须清理失效向量。扩展不可用时，同事务登记待删行号，恢复后在开放连接前清理。
- LocalWatchdog 装配时要求 shadow 声明 `supports_unowned_blocks=True`，并校验默认 Markdown
  端口及其解析后的非空 `root`，使用该目录监听。

配置工厂选中 ES 全文、ES 实体、Milvus 向量或 `milvus_graph` 融合后，在同步装配期经 `preload_backend`
加载 `elasticsearch` / `pymilvus`，记录开始、完成与耗时；仅对依赖导入期间的普通
`Exception` 归一为 `BackendError` 并保留原始异常链，`KeyboardInterrupt` / `SystemExit` /
取消等 `BaseException` 原样透传。客户端连接及索引/集合创建仍在首次使用时执行，直接构造 Store 仍保留
惰性导入；融合后端的图依赖也保持惰性加载。离线后端不预加载上述依赖，
ES 实体未配置 hosts/endpoint 时先返回 None。
融合工厂先校验必填参数和正维度，再预加载 `pymilvus`，最后构造 Store 创建工作目录，
依赖加载失败时不得留下新目录。
正维度规则统一由 `vector_impl/milvus_vector.py` 的 `require_positive_dim` 实现，
向量构造函数与融合工厂共用；融合工厂的错误使用 `milvus_graph fusion` 标明后端。
Milvus 客户端与晚绑定 URI 在同一把建连锁内检查、发布和失效。并发重载按客户端身份与成功重载次数去重。
重载时若 URI 已切换或连接别名丢失，先在锁内清空缓存，再由重试方取新连接。业务读写在锁外执行。
通常只重试一次。仅当首次 `101` 因客户端或重载次数已变化而跳过重载，且重试仍报 `101` 时，
才按重试前获取的客户端与重载次数再判断一次是否需要重载，随后做最后一次尝试。

Milvus 向量后端的 `load_timeout`（默认 30s，须为有限正数）用于集合初始化的共享截止时间：`_ensure_collection` 拆开建集合（不传 `index_params`）、异步建索引（`sync=False` + 本层轮询 `describe_index`，返空继续轮询，`pymilvus 2.4.0` 缺 `state` 键回退 `get_index_state(..., timestamp=0)`）与异步装载（三处装载均传 `_async=True` 关闭 SDK 内部等待，由 `_wait_for_load_complete` 轮询），各步按剩余预算传入正整数秒 `int` 超时（兼容 `pymilvus 2.4.15` 重试总时限），预算耗尽即停发下一轮并抛 `BackendError`，消除无 deadline 无限悬挂（单次 SDK 方法内部若连发多跳 RPC 则各自受当次剩余预算约束）。已有集合直接装载（不新增 `IndexDetail` 权限要求），仅遇明确缺索引错误后才按 `field_name="vector"` 检查（缺失则补建、已有未完成向量索引则等待就绪后再装载）；轮询仅容忍索引暂不可见与集合尚未载入（`code=101`）的短暂窗口，权限、参数、超时等异常立即上抛；初始化失败（含 `BaseException`）释放建连锁、关闭未发布的局部连接且不写入客户端缓存。

- `LocalMarkdownStore` 的正常写入与补偿恢复共享标题渲染；标题、`md_title`、团队坐标与 `memory_class`（含未知非空值）必须通过 `redact_for_log` 记录，日志脱敏不修改实际 Markdown、正文或元数据。
- 文档更新同步写回显式提供的 `md_title`（含仅标题变化和空标题）；缺失时保留文件原标题，daily 文件更新保留原块标题（新建 daily 块优先取 `coords["team"]`，缺失时回落 `md_title`）。标题和正文在同次文件写入及失败补偿中处理。
- 文件编辑工具仅改 USER.md/MEMORY.md 正文时，同步替换标题中对应的旧事实片段并更新影子索引标题；显式改过的标题与 daily 团队标题不自动改写。
- 标题漂移时仅在正文唯一的情况下回退匹配；跨块编辑不按位置推断事实标题。文件编辑的标题同步使用块位置与旧标题区分重复正文，解析标题仅去掉一个 Markdown 标题前缀。
- 文件监听仅在无待确认正文、单一活动文本块且全部历史具有相同可验证用户范围时，
  自动升级外部编辑的旧文本文件。无快照时隐私预检从同一份文本检查脱敏和正文差异，
  已知 hash 也不能跳过脱敏。未知归属不签发还原引用。
- 受保护文档由 `domain_store_impl/protected_documents.py` 在内存检查完整写入块并协调
  片段、Markdown 和 shadow。批量新增文本时先准备所有块的私有状态，再统一发布。
  启用隐私保护后，文本块与经验、视频等专用记录须分批新增。混合批次在任何写入前拒绝。
  文件偏离已提交快照时拒绝文档访问；监听在更新受保护文件和影子索引前重新脱敏。团队和个人
  读取沿用既有 Scope 和成员校验，普通召回仍以已提交的 shadow 为准。硬删除在确认真源
  提交后回收私有片段引用。

1. 所有 Store 必须实现 `store_type()` 和 `health()`（继承自 `BaseStore`）。
2. 实现通过 `@XxxProducer.register("name")` 自注册。
3. 检索型 Store 的 `get` 批量查询时，缺失的 id 从结果中省略（不抛异常）。
4. KVStore 的 `ttl` 单位为秒（float），`0` 表示永不过期。`remaining_ttl` 契约：
   **永久记录返回 `0.0`；key 缺失、已过期但尚未物理删除、或后端无法给出剩余 TTL 一律返回
   `None`**。迁移 / 重新分区只在非 `None` 时写目标，避免把过期记录迁成永久副本。
   声明 `supports_remaining_ttl()` 的后端把 `None` 用于缺失/过期，并在 TTL 读取时保留过期记录。
   协调绑定固定路由端口与 SQLite 实际打开的路径、Redis 连接参数或 PostgreSQL DSN 和表。
   摄入续租只走 `renew_leases`，按完整 Scope 和租约键逐项原子判活、延长到期时间，不写值。
   授权代理逐项校验 UPDATE，明确拒绝的键不得下传。整轮共用单调时钟绝对期限。
   Redis 和 PostgreSQL 复用物理资源摘要校验绑定。监控超时只作用于后台调用，Redis 使用
   独立连接池，前后台都以 bytes 收发，URL 不能覆盖解码方式。PostgreSQL 在池所在事件循环上
   取消超时的查询。SQLite 后台单键读取与过期清理共用本次调用的锁等待预算，退出前恢复
   原 busy_timeout。SQLite 在获得写锁后判断到期，
   过期租约不能恢复，且只检查缺失的 CAS 保留已过期的行。
   `auxiliary_key_max_chars` 描述辅助键字符上限。默认 None 保持历史格式。隐私、加密和
   动态路由返回当前底层上限，分片路由返回透传存储上限。一个命名空间中必须保持上限稳定。
   `backend_info()` 提供启动诊断。SQLite 返回解析后的路径，隐私、加密及动态路由包装转发到
   当前底层实例。分片路由涉及归属存储、分片和透传存储，返回路由后端名称和 `None` 路径。
5. GraphStore 的 `seed_ids` 用于图召回时定位入口节点，匹配语义由后端定义（允许实现差异）；
   可选 `extensions` 承载 `shards`，共享图后端须在截断前按节点标签过滤，普通后端保持不传。
6. FusionStore 的 `FusionRecord` 可部分字段为 None（如只写向量不写文本）。
7. `EncryptedKVStore` 的 `raw_kv_store` 不能指向自身；未配置 raw 依赖时必须在装配阶段报错。
8. `KVStore.mget` 是 `get` 的批量互补：返回与 `keys` 下标一一对应的 `list[bytes]`、任一 key 缺失即抛 `NotFoundError`（与 `get` 一致，不静默省略）、**不去重**、支持重复 key（各下标独立返回，语义同 Redis `MGET`，重复 key 去重由调用方如 `UnitReader.load` 负责，不下沉到本接口）；`encrypted` 的 `mget` 委托 raw 取密文（raw 缺失即抛 `NotFoundError`）后须逐项解密（AAD 绑 key，不可批量统一解密）。
9. 接外部后端的实现统一接受 `ssl_verify` / `ssl_ca_cert`（默认关闭），经 `_support.read_ssl_config`
   读取后由各 builder 自行翻译为客户端参数：redis `ssl_ca_certs`、elasticsearch `ca_certs`、
   postgres/pgvector `SSLContext`（`CERT_REQUIRED` + `check_hostname`）、milvus `server_pem_path`（配
   `secure=True`）、neo4j `encrypted=True` + `TrustCustomCAs`。不做跨后端的 TLS 参数抽象层——各客户端语义切分不同，详见
   [F03-storage-ssl.md](../../docs/features/storage/F03-storage-ssl.md)。
   `SslConfig`、归一（`build_ssl_config`）与 scheme 校验（`require_tls_scheme`）住在
   `common._support`，与出站客户端共用；storage 侧只保留缺证书即报错这条自有策略。
10. `CompositeDomainStore` 的默认首选检索路径是 `RECALL_GET_RANK`；首选路径是实例级稳定值，
    不随请求或健康状态切换，也不加入 Store capability 集合。
11. `StoreManagerProducer.TOP_NAME` 固定为 `store_manager`（F07 从 `storage` 更名）；全局唯一
    manager 由 `globals.store_manager` 指名，`resolve` 三级链（params 显式覆盖 → globals →
    default）解析，未声明实例名抛 `ValidationError`、不做匿名兜底。`CompositeStoreManager`
    通过 `_collect_ports` 全量聚合九类 Store 命名空间中的已声明实例，不按 manager params
    的 Store 引用键选择或匿名新建端口；未声明某类 Store 即无该能力。兼容 Recaller 由
    manager 工厂按数据面配置（`vector_enabled`/
    `graph_enabled`/`layers_index_enabled` 与 `*_recaller` 选择键）在构建期同步组装，装配错误
    fail-fast。recaller builder 会经 `StoreManagerProducer.resolve` 回取本 manager，故工厂先
    预注册再组装打破循环依赖：具名构建用 `config.name` 预注册（recaller 命名空间下具名实例的
    `store_manager` 引用走 `build_named` 命中缓存），匿名构建无缓存键用合成名
    （`__anon_store_manager_{id}__`）预注册并把 manager 引用注入 recaller params（让 builder 内
    `resolve` 走 `cls.dep` 第一分支命中合成名缓存，不触发递归）；模块层面 storage 不导入
    retrieval（工厂内函数级惰性 import）。详见
    [F06-composite-recaller-assembly.md](../../docs/features/storage/F06-composite-recaller-assembly.md)。
12. `DomainStore.scopes()` 枚举 MemoryUnit 真源已有 Scope；分层索引经 `has_*(name)` /
    `xxx(name)` 访问命名端口，Construction、Retrieval、Control 不得直接调用 Store Producer
    解析具名后端（含 `EntityStoreProducer`——F07 起 entity 也经 `manager.entity(name)` 取）。
    九类存储命名空间（含 `shadow_index`）下**所有**具名实例（含 `default`）**声明即端口**（全量聚合）；
    消费者经 `resolve_name` 读 `params.<ns>_store` 键指名端口（值必须是端口名字符串），
    `params.domain_store` 键指名数据面。**manager params 不再用 `<ns>_store` 引用键决定
    默认端口**：`default` 只是端口表里名为 `"default"` 的普通实例。这消除了「manager params
    漏写引用键 → 该能力静默消失」的陷阱（配置合并是实例级整体覆盖，部署一旦覆写
    `store_manager.default.params` 就得全量抄写其全部键）。代价：manager params 里 inline
    声明 Store（`kv_store: {target: ...}`）的写法失效，后端一律经命名空间声明。
    文档模式（F07）的 markdown / shadow 端口同此范式（`has_markdown(name)` / `markdown(name)` /
    `has_shadow_index(name)` / `shadow_index(name)`）；端口方法是 StoreManager ABC 的抽象契约，
    has 方法由 capability 判断默认端口，具名判断由实现提供；未装配时 has 返 False、端口抛
    `UnsupportedStorageCapabilityError`；数据面的 `should_write_document()` 是
    `CompositeDomainStore` 实例属性（装配期经 `document_flag` 归一固化），非 manager 契约。
13. 已接 ConfigSource 的连接型后端支持晚绑定（S08 / F01 §2.1.4）：在取客户端/连接路径
    `fetch` 对应 key，值变化则重建连接（同实现换 Redis URL / db_path 走此路径，不必多实例）。
    当前 ENTITY 的 ES 地址在构造期固定；PR1-1 启用部署保护时，受保护索引位置的初始覆盖
    与运行时变更由 EncryptionBoundConfigSource 拒绝，须重核查后重装配。
    异质 Store 级 `*.active` 切换由 `config.routing.Routing*Store` 承担（F01）；
    多套完整 `StoreManager` 实例的动态选用由 `config.routing.RoutingStoreManager` +
    `store_manager.active` 承担（F02/F07）。二者均为产品手工注入（方案 A），不改默认拓扑、
    不注册内置 `target: routing`。

14. **上层握共享 manager 入口，勿构造期握死某一实例的裸端口**
    Engine / Retriever / IndexBuilder / Recaller 共享的全局 manager 可以是
    `RoutingStoreManager`。`RoutingStoreManager` 的 `kv(name)`/`vector(name)`/… 返回按
    `(capability, name)` 缓存的惰性代理（`_LazyStorePort`），使构造期 `self._vector =
    manager.vector()` 仍随 `store_manager.active` 重解析；`domain_store(name)` 返回按 name
    惰性缓存的 `RoutingDomainStore`。EncryptedKV 为 F04 opt-in，只包在各预装实例内部 KV
    （若启用），不在 `RoutingStoreManager` 外包一层。
15. **数据面参数一律住 `domain_stores.<name>`（F07）**：`store_manager.<inst>.params` 不承载
    任何数据面配置——九类端口由命名空间全量聚合，与 params 无关。`preferred_retrieval_pipeline`
    / `kv_store` / `domain_store_target` / 七个 `*_recaller` 选择键全在
    `params.domain_stores.<name>` 里。**继承只有一条规则、对所有键统一生效**：`default`
    entry 是 base，命名 entry overlay 在其上，再经 `ComponentConfig.get` 回退 globals。
    base 是必需而非便利——`Factory.dep` 读 `config.params` 直读不回退 globals，命名 entry
    漏掉 `*_recaller` 键会让 `dep` 匿名新建一套不共享的 recaller，装配不报错、退化全静默。
16. **命名数据面（F07）**：`manager.domain_store(name)` 多槽，多套命名数据面共享同一物理
    Store 集、差异仅在检索 profile（`preferred_retrieval_pipeline` + recallers 组合）；
    `domain_stores` 段可显式声明 `default`（它同时是 overlay base），
    整段缺省时仍建出全默认的 `default` 数据面。`bind_domain_store(ds, name)` 供手工/测试
    接线。跨 Store 集的整栈切换走 Routing，不属命名数据面语义。
17. **纯点读/列表读注入 KVStore 端口**：Dedup `_load_unit` / Governor `_find` / Evolver
    源读 / KeywordRecaller 实体扩展等纯点读场景注入 `manager.kv(name)` + `load_units`；
    control 面（`LifecycleManager` / `EvolveJob` / `MiddleToLongJob`）真源读写全部直连
    `manager.kv(name)`（点读 `load_units` / 列表 `list_units` / 枚举 `kv.scopes()`，lifecycle
    回写 `memory_key`+`dumps` 同 ForwardIndexBuilder 模式）——均不注入 DomainStore（运行期持
    最小接口，F07 决策 10 修订并推进到 control 面）。**Engine 例外**：`CloudEngine` 与
    `AgentEngine` 的 MemoryUnit 读取（点读、列表、`scopes()` 枚举、evolve 候选 resolver）经
    注入的 `DomainStore` 完成（文档模式分流 shadow、非文档模式分流 KV，对齐数据面抽象）；
    CloudEngine 的记忆 get/list/scopes 及其权限事实由 DomainStore 真源提供；文档写入经
DocumentIndexBuilder 委托 DomainStore，ShadowDedup 读取 shadow。文档模式下二者的
    `update` SUPERSEDE / `delete` FORGET·ARCHIVE 在 engine 侧绕过 `KVLifecycleManager` 直接
    落 shadow（engine 侧绕过是 F09 决策 2 既定范式；`KVLifecycleManager` 的
    `supersede`/`transition`/`sweep` 已注入 `domain_store` 文档分流，见
    [F09](../../docs/features/control/F09-agent-engine-doc-mode-read.md)）。
    `InMemoryEngine` 仍直连 KV（非文档模式、KV 即真源）。`LifecycleManager` 已注入
    `domain_store` 文档分流（#261 覆盖 `transition`/`sweep`，本次补 `supersede`）。
    Schema/middle 的 KV 耦合不因文档开关自动消失，不能承诺所有组合均已适配。DomainStore 消费方
    有检索路径（`PipelineRetriever`）、一体化写路径（`UnifiedIndexBuilder`）与 Engine 读取路径
    （`CloudEngine`/`AgentEngine`）。

18. **看门狗只删 active，历史状态不因 md 块消失而清掉**
    `_sync_one` 用该文件的全部已知正文判重，纠正、遗忘或归档的正文都不会因同步重新生效。归档流转移除普通记忆的 Markdown 块，历史单元保留在影子索引。
    普通正文的 hash 完全消失时，删除全部匹配的 active 行，历史记录仍保留在 shadow。
    `list_units_by_md` 的 `lifecycle` 参数承载该过滤。写入和看门狗在读取旧状态前，
    通过 `document_operation` 获取文档根目录与索引资源锁，持有到完成或补偿结束。
    共享任一资源的操作串行，根目录与索引均独立时可并行。整组锁共用等待预算，
    超时释放已取得的锁并抛后端错误；等待期间关闭的看门狗不再访问依赖。

### 内存索引过滤

内存全文 `search`、向量 `search/recall` 在 top-k 前执行 FilterExpr，比较复用
`common.type_def.matches_filter_value`；与 KV 真源复核保持相同的标量/数组/缺值语义。
层级六字段读取索引投影，显式 metadata 命名空间独立，Scope 仍由端口原生隔离。

内存向量与全文索引在实例锁内修改或取得稳定快照，评分/过滤/排序在锁外执行；
全文文档与分词数据必须成对发布及取快照。索引持有输入副本，get 返回副本，
更新替换记录而不原地修改，避免外部对象绕过锁改变查询快照。

### 时间投影

SQLite KV 的 `scan` 与 `migration_records` 使用区分大小写的字面前缀比较；
通过 `instr(key, ?) = 1` 保留 NUL 后的字符比较，不能依赖 TEXT `length` 截取前缀。
不得使用裸 `LIKE`，避免 `%`、`_` 被解析为通配符或 ASCII 大小写混同。

SQLite 影子索引的 temporal 列复用 common/time_utils.epoch_ms，与构建投影和真源过滤一致；缺值哨兵保持字段原有契约。

### 结构查询消费

CompositeDomainStore 与 KeywordRecaller 的真源候选检查传入完整 ParsedQuery；
不得仅传时间字段，否则会遗漏结构过滤。API 负责鉴权，数据面消费已授权的 Scope 与谓词。


### 正排 KV 真源领域读取

StoreManager.domain_store_for_kv(name) 定义可选领域读契约，默认抛不支持错误，不依赖具体实现。
CompositeStoreManager 实现该方法，返回显式绑定受管 KV 的领域门面，用于正排写入前复核。
该门面仍执行 memory_unit 授权并通过受管 KV 代理读数，不借用默认数据面的真源端口、
文档模式或召回配置，不注册或替换 manager 的具名数据面。

KVStore 通过 supports_compare_and_swap 声明单键原子条件写能力；DomainStore 的领域更新契约独立，
公共领域接口没有 CAS 端口。KVStore 的可选 `compare_and_swap` 与 `compare_exchange` 语义见
[S06 存储规约](../../docs/specs/S06-storage.md)。Registry 并发仍依赖单写者声明。

SQLite Registry 单写声明使用固定路径旁的锁文件，POSIX 用非阻塞 flock，Windows 用
msvcrt 非阻塞字节锁；重复写者返回 ConflictError，release/close 必须关闭持锁句柄。

Neo4j 启用 SSL 时在装配与 URI 晚绑定处验证 TLS scheme，显式加密与自定义 CA 同时传给驱动；health 只探测，首次写入前创建唯一约束。

召回 trace：CompositeDomainStore 的线程池每次提交独立 copy_context；KeywordRecaller /
VectorRecaller 在 debug 记录逻辑召回语法，ElasticsearchFulltextStore 在 debug 记录已编译
DSL。只记录查询/过滤与向量维数，不记录凭证或完整向量；正文/过滤值的日志保护由
内置 trace sink 处理。

团队文档与普通项目文件共用存储事务和资源锁；_md_path.py 统一处理团队键验证及双向路径映射。读改必须保留团队坐标。Shadow 的类别、团队过滤复用 SQL 编译器；向量路径的选择和排除团队的过采样边界见上方 scope 原生隔离条目。

群体项目日记沿用每项目每天一份 Markdown，来源坐标由 Shadow 保存。重复正文无法唯一定位时拒绝 API 写改。授权的遗忘和删除可清理正文已缺失的索引条目。看门狗对仍存在的日期文件保留旧索引，只将可确认归属的新正文恢复为同用户私有条目。恢复时保守继承可能被改写条目的凭据分类。

### 共享经验文档

经验正文存为 Markdown 根下 `memory/experience/EXPERIENCE.md` 的列表，同目录 `.EXPERIENCE.meta.json`
记录索引重建所需的稳定 ID 和完整作用域。同一文件只接受一个组织和空间。
存储和看门狗使用同一固定路径和配对格式，修改正文或删除条目时按 ID 同步。
共享日期文档仅由 Project 路径识别，Team、Group 和 Agent 集体文档只使用 MEMORY.md。
长期摘要 Markdown 仅保存正文，影子库按文档路径及正文摘要绑定来源校验信息。摘要的无筛选文档扫描指定 `require_complete=True`，禁止将解码失败的缺项视为已删除。
经验和普通文档数据面通过 `DocumentShadowIndex.scopes()` 的类型条件枚举作用域。
Swarm 内置 SDK 文档模式的技能文件由文档构建器直接交给宿主技能库。

普通文档记忆巩固通过 DomainStore 读取有界增量，并在文档写窗口内比较已读条目与当前版本后提交。巩固和画像的消费进度独立，采用影子索引的提交序号。巩固游标按任务目标和来源 Scope 保存。持久簇按目标保存条目引用与向量，读取时复核当前正文、状态和授权 Scope。默认索引由 DomainStore 复用具名 KV，按原子批量条件写入能力装配。簇成员和已读标记使用独立命名空间，两条真源记录和检索修复记录原子提交。

### 视频资源清单

`video_impl/video_resources.py` 是私有实现，提供本机资源 SQLite 事务和资源级非阻塞 OS 租约。清单记录视频资源与记忆 ID、图片版本和生命周期；记忆正文、标签仍以既有 MemoryUnit 真源为准。该本机媒体台账不是新增 StoreManager 端口，不代替 KV/Markdown 或检索索引。

本机视频台账连接启用 WAL 与15000毫秒 busy_timeout；写事务仍由 SQLite 串行化。WAL 不提供无限并发或消除所有写锁等待，不改变跨进程资源租约。

## 图片流水线约束

`media_revisions.py` 准备有界原件/附件分块并核验，by-source 单值 CAS 同时发布 active_revision 与正文。`kv_impl/media_revision_kv.py` 在普通读写中解析稳定 /memory 别名，删除保留墓碑以防复活。物理 KV 必须具备原子 CAS 与明确持久性，FS 契约保持原状。

- 普通 Markdown 与图片 KV 真源可共用 CompositeDomainStore；图片只由 KV 提供 get/list/生命周期更新，先合并再筛选计数分页，不复制正文到 Markdown。媒体视图装配保留原普通持久 KV。


## 音频流水线

audio_evidence.py 使用 scoped KV 保存转录、语义及可选原件，核验后条件发布分析清单和源映射；scoped_evidence_ledger.py 以原始值 CAS 维护音频事项账本。

媒体跨组件调用使用 `AudioEvidenceStore.read_attachment` 与 `MediaRevisionStore.put_immutable`；前者保留附件摘要和预算校验，后者保留不可变写入与回读核验。

MediaRevisionStore.delete 校验来源、预期 revision 并 CAS 墓碑，重复删除幂等；active_records 在容量计数前排除墓碑和非 active/archived 记录。正文与分析附件同时持久化文字和视觉编码空间标识。

media_purge.py 统一按 scoped KV 清理媒体资产，CAS 在途登记阻止硬删误报成功。图片最小墓碑不保留 unit；历史/未发布块、缓存与来源消息一并删除。音频 purge 清理共享 asset 证据及账本，来源映射条件删除。后端失败和未核对的在途写入必须报错。
