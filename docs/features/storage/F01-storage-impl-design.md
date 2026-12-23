# F01 — 存储层实现规约（jiuwen_memory/storage/*_impl）

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-06-24 |
| 影响范围 | jiuwen_memory/storage/{kv,vector,fulltext,fusion,graph,fs}_impl/，docs/specs/S06-storage.md（如有） |
| 测试基线 | `pytest tests/unit/storage tests/integration/storage` 全绿（真实后端 redis/milvus/es/nano-graphrag/postgres 未配置或不可达时按约定 skip；PostgreSQL 真库由 `AGENT_MEMORY_TEST_PG_DSN` 启用，openGauss 真库由 `AGENT_MEMORY_TEST_OPENGAUSS_DSN` 启用） |
| Refs | #269 |

> 本文档归档**存储层各后端实现的规约**：每个 `*_impl/` 实现对应哪个接口契约、注册名（`target`）、必填/可选参数、scope 隔离方式、CRUD/search 语义与各自取舍。接口契约本身（方法签名、错误语义、不变量）归 `docs/specs/S06-storage.md`；本文聚焦「当前有哪几种后端、各自怎么落地、为什么这样选」。

---

## 背景

本文覆盖 6 类基础 Store 契约（`kv` / `vector` / `fulltext` / `fusion` / `graph` / `fs`），每类各有一个或多个后端实现。装配按「两级命名空间 + Producer」选用：配置里 `kv_store.<实例>.target: redis` 即选 Redis 后端，参数走 `params`。所有实现共享三条铁律：

1. **接口与实现分离**：顶层 `jiuwen_memory/storage/<type>.py` 是纯抽象 + `XProducer` 工厂（声明 `TOP_NAME`）；实现在 `jiuwen_memory/storage/<type>_impl/*.py`，文件尾部 `@XProducer.register("target")` 自注册，`import jiuwen_memory.storage` 即注册（未安装三方依赖仍能 import + 注册；配置选中的 ES/Milvus 依赖在装配期预加载，缺失时即报 `BackendError`；直接构造 Store 及其他后端保留惰性导入）。
2. **scope 原生隔离**：所有实现按 `Scope(org/space/user/agent/session)` 隔离。两种落地范式见下「scope 隔离范式」。
3. **错误语义统一**：业务异常（`ConflictError`/`NotFoundError`/`ValidationError` 等 `AgentMemoryError` 子类）由实现按契约主动抛出并原样透传；后端 I/O 的非预期异常经 `_support.wrap_backend` 归一为 `BackendError`。

配置选中 ES/Milvus 但未安装客户端的自建环境现在会在装配期失败；部署需安装 `.[deploy]`
或所选客户端。预加载只前移导入，不建连、不建索引；它缓解服务运行期冷加载，
不代表已定位或修复 Windows loader 底层机制。

### scope 隔离范式（`_support.py`）

| 范式 | 工具 | 适用 | 语义 |
|---|---|---|---|
| **版本化定长命名空间** | `scope_namespace` / `scope_path_parts` / `scope_namespace_key`（段渲染底层是 `scope_segments`） | kv / es / vector / lock（`v2/` + 五段）；fs（`v2` 目录 + 完整 scope 的 SHA-256 摘要）；graph / fusion-graph（按段长前缀拼接同一摘要） | scope 折成 `org/space/user/agent/session` 定长五段（空维用 `_` 占位，`%`、`/`、`:` 可逆转义），再带版本分量拼进 key/路径/namespace；FS 目录名固定为完整 scope 的 64 字节 SHA-256 摘要（不截断、不依赖短指纹），ES 超长物理 `_id` 改存摘要（≤512 字节，逻辑 ID 从 `_source.logical_id` 取）；旧版本编码的键不读也不枚举，不同 scope 互不可见，**精确匹配**该 scope；ES 查询带 `scope_version`、Milvus 过滤带 `id like "v2/%"`，搜索与点读/删除同版本 |
| **维度等值过滤** | `scope_dims(scope)` | vector / fulltext（检索型后端） | 对非空维度施加等值约束；`org` 非空时即便 `space==""` 也下推 `space == ""`，避免空 space 查询跨到其他 space |

---

## 决策：各类后端实现规约

### KVStore（`storage/kv.py` · `KvProducer` · TOP_NAME=`kv_store`）

真源键值存储。`scope` 隔离、`ttl` 以秒计（`0`=永不过期）、值以 `bytes` 收发。

| target | 类 | 后端 | 必填参数 | 可选参数（默认） | 隔离 | 关键语义 |
|---|---|---|---|---|---|---|
| `memory` | `InMemoryKVStore` | 进程内 dict | — | — | scope 折五段命名空间键 | `ttl` 过期在 get/exists/scan 时**惰性清除**；`list` 使用公共 MemoryUnit 过滤/计数/分页 |
| `sqlite` | `SQLiteKVStore` | 标准库 `sqlite3` 落盘 | — | `db_path`(`agent_memory.db`) | scope 五维各落一列，主键 `(org,space,user,agent,session,key)` | 跨进程/重启保留；`check_same_thread=False` + 一把锁串行化（HTTP 多线程）；过期行读时过滤 + 惰性删；`":memory:"` 为进程内；旧表迁移到空 `space` |
| `redis` | `RedisKVStore` | Redis（`redis-py` 惰性导入） | `url` | `host`/`port`(6379)/`db`(0)/`password` | key 前缀 `org:space:user:agent:session:<key>` | `insert`=`SET NX`（已存在→`ConflictError`）、`update`=`SET XX`（不存在→`NotFoundError`）；`ttl`→`px` 毫秒；`scopes()` 扫 `*` 还原五段 |
| `postgres` | `PostgresKVStore` | PostgreSQL（`asyncpg` + 每实例连接池（F05 桥接），惰性导入） | `dsn` | `schema`(`public`)/`table`(`agent_memory_kv`)/池大小/`auto_create_schema` | scope 五维各落一列，复合主键 | 条件式 `ON CONFLICT` 原子区分活跃冲突与过期覆盖；TTL 用库侧 Unix 秒，读取过滤过期行；`scan` 用 `starts_with` 做字面前缀；`list` 使用公共 MemoryUnit 过滤/计数/分页 |

> 上述四个真源后端与 `encrypted` 装饰器同实现 `KVStore` 契约 + 同一字节编码；`list` 当前都使用公共兼容路径完成
> MemoryUnit 过滤、精确计数、稳定排序和分页，装配替换后上层语义不变。
> **`mget` 落地差异**（批量点读，返回与 `keys` 下标一一对应的 `list[bytes]`，不去重、支持重复 key；任一 key 缺失即抛 `NotFoundError`，与 `get` 一致）：`memory` 逐 key 走 `_live`，缺失即报（无往返开销）；`sqlite` 单条 `IN` 查询召回命中 → 按位置组装，缺失报错（`WHERE` 过滤已过期行，与 `list` 同款，惰性删仍走单 key 的 `_live_value`/`get`）；`redis` 原生 `MGET` 一次往返，redis 返回的 `None` 位归一为 `NotFoundError`（省逐条 `get` 网络往返）；`postgres` 单条 `ANY` 查询召回命中后按输入位置组装，过期或缺失 key 统一报错；`encrypted` 委托 raw `mget` 取密文（raw 已保证全命中）后逐项解密（AAD 绑 key，不能批量解）。

### VectorStore（`storage/vector.py` · `VectorProducer` · TOP_NAME=`vector_store`）

向量 ANN 索引 + 按 id 正排。`insert/update/delete/get` 走主键 CRUD，`search` 走近邻检索，`recall` 在召回请求内按需回带命中行 payload（`metadata`）；`id` 是 scope 内逻辑主键，外部后端可用 `scope + id` 生成物理主键，`metadata` 承载标量、`filters` 为 scope 之外的谓词。

> **`recall` 与 `search` 的取舍**：`search` 仅返回 `ScoredID`（id+score），是 vector/fulltext/fusion 三类 search 的共用纯净契约，不承载 payload；`recall` 是可选能力，基类默认抛 `NotImplementedError`，子类按需 override。远端后端（milvus / pgvector）override 后把"召回 + 取 metadata"合并为一次请求，省掉调用方再发一次 `get` 的 RTT；未 override 的后端由调用方 `VectorRecaller` 捕获异常回退到 `search + get` 两段式。`output_fields` 当前仅认 `"metadata"`，其余值忽略并记日志。

| target | 类 | 后端 | 必填参数 | 可选参数（默认） | 隔离 | 关键语义 |
|---|---|---|---|---|---|---|
| `memory` | `InMemoryVectorStore` | 进程内暴力余弦 | — | — | scope 折五段命名空间键 | `search` 暴力算余弦、过滤 `score>0`、降序 top-k；维度一致性由调用方（同一 Embedder）保证；**`recall` override**：search 的薄包装，单次遍历内按 `output_fields=["metadata"]` 回带 metadata（内存零 RTT，仅为与远端后端契约对齐） |
| `milvus` | `MilvusVectorStore` | Milvus（`pymilvus` 2.4+，配置工厂装配期预加载依赖，客户端惰性连接） | `uri`、`dim`（>0，回退 `globals.embedder_dim`） | `host`/`port`(19530)/`token`/`collection`(`agent_memory_vectors`)/`metric_type`(`COSINE`)/`consistency_level`(`Strong`)/`scope_field_max_length`(256)/`id_max_length`(512) | scope 五维落标量字段，表达式 `scope_x == v` 约束 | 首次连接 `_ensure_collection`（建 schema：id/vector/5×scope/metadata-JSON + AUTOINDEX；`id` 主键 VARCHAR 上限按 `scope_namespace_max_length(scope_field_max_length) + 1 + id_max_length` 的新编码最坏转义长度建表，旧集合须重建/迁移）；**Strong 一致性**保证 read-after-write；`insert` 先 query 查重→`ConflictError`，`update` 查缺→`NotFoundError` 后 `upsert`，**`upsert` override** 直接走原生 `client.upsert` 省去 `_existing_ids` 查重（索引写入热路径优先调用）；运行期别名丢失重连，集合未载入复用原连接重载，避免遗留独立连接或关闭共享别名。通常最多重试一次。若因其他请求已完成恢复而跳过重载，重试时的 `101` 可能来自新一轮卸载，因此允许再检查一次集合是否需要重载并做最后一次尝试。重试沿用原一致性重新预检。原生 `insert` 不按主键去重，发起插入后只允许明确的连接别名缺失触发重试；`score`=Milvus distance（COSINE/IP 越大越近、L2 越小越近）；**`recall` override**：`output_fields` 含 `metadata` 时把 search 的 `output_fields` 扩为 `["logical_id","metadata"]`，一次请求回带 metadata（省去再 `get` 的 RTT 与 vector/scope 字段无效回传） |
| `pgvector` | `PgVectorStore` | PostgreSQL 16 + pgvector ≥0.8.0（`asyncpg` 惰性导入，F05 桥接） | `dsn`、`dim` | `schema`/`table`/`metric_type`/`index_type`/HNSW 与池参数/`auto_create_schema` | scope 五维与逻辑 id 组成复合主键，search 按 scope 维度过滤 | HNSW + iterative scan；COSINE/L2/IP 均转为高分优先；FilterExpr 在 top-k 前编译为参数化 jsonb SQL；`update` 不改 scope；`index_type=none` 在事务内禁用 index scan 做精确搜索；**`recall` override**：与 `search` 共用同条 KNN SELECT，仅在 SELECT 列追加 `metadata` 一次回带（pgvector 本就一条 SELECT，比 milvus 合并请求更直接），省去再 `get` 的往返 |

> `dim` 必须 >0，构造期即校验（缺失或回退后仍为 0 → `ValidationError`）。

#### openGauss DataVec 向量后端（2026-11-19）

- `vector_store.<name>.target: opengauss` 注册 `OpenGaussVectorStore`；必填 `dsn`、`dim`，默认 `schema: public`、`table: agent_memory_vectors`、`metric_type: COSINE`、`index_type: hnsw`。同一实现可分别装配 default、layers_l0、layers_l1，不改变上层 VectorRecaller、chunk→unit MaxP 或 RRF。
- 使用原生 `vector(n)` 和 `USING hnsw`，不检查/安装 PostgreSQL pgvector 扩展。首版只开放 HNSW 与 `none` 精确模式；不把未验证的 DiskANN 跨轮顺序作为默认行为。HNSW float32 维度保守限制 2000，精确模式允许 16000；目标版本的实际限制仍须真库验证。
- HNSW 查询在事务内用一条 `set_config(..., true)` 设置 `hnsw_ef_search`（默认40，按TopK扩到至少4K、封顶1000）、`hnsw_iterative_scan=strict_order`、`hnsw_max_scan_tuples`（默认20000）。strict_order 保证返回顺序，不承诺精确最近邻或强过滤下必然补足K。SELECT 只计算一次距离（`embedding <op> q AS distance`），`ORDER BY distance` 仍命中 ANN 有序路径，分数在 Python 侧由距离换算；原写法在 SELECT 与 ORDER BY 各算一次距离，top-200 时服务端 6.2ms→3.7ms。精确模式用 `ORDER BY distance + 0.0` 阻止 ANN 有序路径，即使表上已有HNSW索引。
- 调参实测（LoCoMo conv-26 两批各约560条记忆、152个查询、top-200）：单用户量级下优化器按代价走 scope B-tree 或顺序扫描后排序，结果即精确，`ef_search`（40–800）、`iterative_scan`（strict/relaxed/off）均不改变延迟与召回，HNSW 仅在某个 scope 占全表比例较大时才会被选中。多租户压测（同一批记忆复制为 N 个 user scope）：N=100 时强制走 HNSW 每查询只返回约1条（过滤后补不足）、N=30 时 recall@200 降到0.59（strict）/0.85（relaxed），因此不默认改为 relaxed、不强制索引扫描，保持由优化器选择 scope 过滤路径。BM25 的 `max_score_ratio`（0.5–1.3）与 TAAT 在该规模上命中条数与延迟无差别，保持官方默认 1.05 / DAAT。
- COSINE 返回 `1-distance`，L2 返回 `1/(1+distance)`，IP 对负内积取反，全部高分优先；向量值须有限且可用float32表示，COSINE拒绝零向量。`recall` 在同条查询回带metadata，`search`仅返回ID和分数。
- 外部运行环境安装与目标库匹配的官方openGauss psycopg2及libpq；本包不新增/捆绑PyPI psycopg依赖，避免改变F05既有分发合规约束。驱动仅首次使用时导入，未安装仍可注册/装配，访问时明确报BackendError。开发机测试使用的psycopg2-binary不作为生产兼容证据。
- 每实例惰性、有界连接池（min=1/max=8，connect_timeout=10秒）；`min`仅控制首次预建数量，健康空闲连接均保留，物理连接（含正在建立的连接）不超过max。`pool_timeout`默认30秒，容量耗尽时限时等待，0表示立即失败；它只限制容量排队，不包含独立的建连/查询耗时。超时归一为BackendError。连接建立/事务重置在借还锁外进行，归还会回滚未结束事务、丢弃已关闭/未知状态或重置失败的连接，不在每次借用前额外SELECT 1或自动重放失败SQL。DSN支持ConfigSource晚绑定，独立初始化锁串行建池，旧请求归还不等待慢建连/DDL；旧池待已取得lease的请求（含排队者）排空后关闭。`close`幂等、排空而非强断活跃事务，后续显式调用仍可惰性重建。`ssl_verify=true`要求CA并以libpq关键字强制verify-full，连接串不能覆盖降级。每次调用独立事务，不共享跨Store事务。拒绝仅把psycopg2池min提高到max（首次全预建、掩盖min与保留数量语义）；拒绝无期限等待或为降时延减少TopK/一致性。
- CRUD以完整五维Scope+ID为主键；search使用公共scope_dims层级过滤。完整FilterExpr编译为参数化JSONB SQL，使用JSON字面量而非新版本PG的jsonb_build_object/to_jsonb；保留标量/数组/缺失键语义。支持unit_id反查与分片包装层的过滤/资源标识契约。
- 不依赖库的SQL兼容模式：openGauss默认A兼容会把`''`存成NULL，空Scope维度因此违反NOT NULL。五维Scope列统一以`#`前缀落库（空维度存`#`），读写与检索经同一`scope_value`转换，对上层不可见；列定义不带`DEFAULT ''`。代价是物理值不再等于原Scope字符串，直接读表的外部工具需去掉前缀。拒绝的方案：要求部署建PG兼容库（多一个隐式部署前提，默认库直接写入失败）；允许NULL并用空值安全比较（主键不能含NULL，且需改动全部谓词）。
- metadata GIN索引使用默认`jsonb_ops`：openGauss的GIN只提供`jsonb_ops`/`jsonb_hash_ops`，没有`jsonb_path_ops`；`@>`包含过滤仍走Bitmap Index Scan，代价是索引略大。
- 写入在表级逻辑advisory lock内预检整批冲突/缺失，再写入；新增冲突报ConflictError、更新缺失报NotFoundError，批次整体回滚。此锁序列化本适配器同表写入，优先正确性，不把初版当高写并发优化。
- 离线验证覆盖工厂、SQL/过滤/Scope、分数方向、事务回滚/池释放/换池、DDL及非法输入。真库入口 `tests/integration/storage/test_integration_opengauss.py`，由 `AGENT_MEMORY_TEST_OPENGAUSS_DSN` 启用；未配时skip，已配置但后端故障则失败。
- 真库验证（openGauss-lite 7.0.0-RC3 master 2026-08-19 构建，aarch64；psycopg2-binary 2.9.13）：默认A兼容库与PG兼容库上最新集成测试各13项过12项（含池突发复用/SET LOCAL隔离与全文payload一致性），唯一失败为下文BM25显式ROLLBACK门禁。Linux storage/retrieval/config 单测2097通过、2跳过；此次优化不解除生产前置门禁。另验证：3万条64维向量HNSW recall@10与精确扫描一致（10/10）；目标Scope仅30条弱匹配、其余3万条强匹配属其他Scope时，top_k 5/10/30/200均返回正确条数（BM25同）。


### FulltextStore（`storage/fulltext.py` · `FulltextProducer` · TOP_NAME=`fulltext_store`）

全文倒排。`search` 走关键词相关性，`filters` 承载 scope 之外的谓词。可选 `recall`
与向量端口采用相同 payload 契约；KeywordRecaller 优先请求完整 metadata，仅在
`NotImplementedError` 时回退 search + get，旧后端无需改写，真实错误不降级。完整 payload
保留 `unit_id` MaxP、`entities` 实体扩展及任意自定义键；不为此改变原 search/get 输出。

| target | 类 | 后端 | 必填参数 | 可选参数（默认） | 隔离 | 关键语义 |
|---|---|---|---|---|---|---|
| `memory` | `InMemoryFulltextStore` | 进程内词重叠计分 | — | 依赖 `tokenizer`（`dep`，缺省 `whitespace`） | scope 折五段命名空间键 | 分词复用注入的 `Tokenizer`（与构建侧同实例=同词表）；`score`=命中词数/文档词数模拟 BM25；降序 top-k |
| `mysql` / `mariadb` | `MySQLFulltextStore` | InnoDB FULLTEXT（PyMySQL） | `dsn` | `table`（`agent_memory_fulltext`）、`min_token_size`（3）、`candidate_limit`（1000） | 点操作精确匹配五维 Scope，检索按有效维度过滤 | 预分词后按数据库相关度截断候选，再按词重叠比例重排，详见 [F15](F15-mysql-fulltext-backend.md) |
| `elasticsearch` | `ElasticsearchFulltextStore` | Elasticsearch（`elasticsearch-py` 8.x，配置工厂装配期预加载依赖，客户端惰性连接） | `hosts` | `index`(`agent_memory_fulltext`)/`username`+`password` 或 `api_key`/`text_field`(`text`)/`refresh`(`false`) | scope 落文档 `scope.{dim}` 嵌套 keyword，`term` 过滤非空维 | 首次连接 `_ensure_index`：`metadata.*` 字符串**动态映射为 keyword**（精确等值/集合/包含；text 分析器会拆词小写化导致匹配不上），数值/布尔动态推断支持 range；`insert`=bulk `create`（409→`ConflictError`），`update` 先 `mget(..., source=False)` 查缺→`NotFoundError` 再 bulk `index`，`delete`=bulk `delete` 按物理 `_id` 精确删（实时可见，scope 隔离由 `_doc_id` 编码保证；完整物理 ID 超 512 字节时改用 `v2/h:<sha256>`，逻辑 ID 从 `_source.logical_id` 取）；`refresh: wait_for` 让写入对随后 search 立即可见；`search` 与 `recall` 共用索引实际 analyzer 分词、停用词过滤及 OR term + scope/filters 查询并按需裁剪 `_source`（`search` 仅拉 `logical_id`，`recall` 仅在请求 `metadata` 时加拉 `metadata` 并拍平嵌套命名空间，不回传正文），`score`=BM25 `_score` |

#### openGauss BM25 全文后端（2026-11-19）

- `fulltext_store.<name>.target: opengauss` 注册 `OpenGaussFulltextStore`；必填`dsn`，默认`schema: public`、`table: agent_memory_fulltext`。分别给default、layers_l0、layers_l1指定不同表即可复用现有分层召回；与openGauss VectorStore共存时继续使用现有RRF，不改上层检索编排。
- `search` 与 `recall` 共用同一安全 SQL 路径；请求 metadata 时只在已校验的 SELECT 增加完整 `metadata::text`，一次取回 id/score/metadata，KeywordRecaller 不再额外 get。未请求时不读取 payload，search/get 输出不变；保留每次 EXPLAIN、索引名缓存及未知索引名重查校验。`RoutingFulltextStore` 透明转发；`shard_routed` 保持基类默认不支持，由 recaller 回退既有 search/get，不扩大分片变更。授权仍走 manager 的 SEARCH 代理。
- 使用单字段`USING bm25(content)`和`content <&> query DESC`，保留数据库Jieba分词与正向原生BM25分数。此后端不提供ES DSL、短语/模糊/前缀匹配等价性；不能用它替代`write_document=true`的DocumentShadowIndex。
- 建池时按 `表::regclass` 查目录，确认存在有效、非partial、单列content的BM25索引并缓存索引名（预建表的索引可任意命名，因此按目录发现而非按名字推算）；之后检索不再查目录。每次检索在一个事务内用一条 `set_config(..., true)` 设置全部本地参数，再执行 `EXPLAIN (FORMAT JSON)`：仅接受Limit/Result包裹、使用缓存中BM25索引的有序Index Scan；计划用到不在缓存中的索引名时（索引被重建或改名）重查一次目录再判，仍不符合则报BackendError，不退回无索引评分。EXPLAIN 取得的表与索引 AccessShareLock 持续到事务结束，校验过的计划不会被并发DDL作废。热路径包含3条显式SQL（参数、EXPLAIN、查询）及事务提交；驱动还可能为隐式BEGIN单独往返，不把协议往返总数保证为4。
- 拒绝的方案：每次检索前查目录（6表JOIN约2ms，占单次检索近一半，且索引被删除时EXPLAIN本身已能发现）；去掉EXPLAIN（openGauss BM25分数依赖索引扫描上下文，计划走错会返回错误分数，与pgvector距离算子走不走索引都正确不同）。
- Scope和完整FilterExpr直接放入同条检索SQL的WHERE、早于最终LIMIT；不先截断全库TopK再在Python过滤。`bm25_topk`只作为首轮候选设置，按数据库当前5..200范围收敛；最终SQL LIMIT仍取请求K。过滤后补足依赖目标BM25扫描的扩候选行为，必须以真实数据验收。
- `bm25_k1`默认1.2（0..3）、`bm25_b`默认0.75（0..1）、`max_score_ratio`默认1.05（0.5..1.3），全部经事务级`set_config(..., true)`（等价SET LOCAL）设置，避免污染连接池；不照搬压测使用的ratio=0.5剪枝配置。全文和向量共享外部psycopg2连接基础，但默认各持独立池和事务，不因此获得跨Store原子写入。
- 整批冲突/缺失在逻辑写锁下先查再写，避免适配器自身的正常重复插入在已知有回滚缺陷的旧BM25版本中触发无意义索引写入。真实索引内部失败仍返回BackendError，不自动REINDEX、不吞错、不承诺修复数据库缺陷。
- **生产前置门禁**：目标openGauss版本须支持普通ROLLBACK/SAVEPOINT后索引仍可用。真库测试显式覆盖写入后ROLLBACK/SAVEPOINT和后续BM25查询，失败必须阻止验收，不把它转成skip。上述7.0.0-RC3 master构建实测：SAVEPOINT回滚通过；**显式ROLLBACK后索引被标记需REINDEX**，此后所有会话（含新连接、其他事务成功提交之后）的BM25查询均报错，直至REINDEX。适配器的预检已避免冲突与非法批次触发该路径，但写入中途断连、超时、取消或提交失败仍会触发；该构建不满足生产门禁，修复位于openGauss开发分支，需随目标发行版验证。
- 离线测试覆盖注册、CRUD/Scope、批量预检、文本/JSON验证、BM25参数、索引目录识别、无索引/错误执行计划拒绝，以及两个适配器通过既有Recaller与RRF的接线。
- 端到端：LoCoMo conv-26（419轮、152题，DeepSeek-V4-Flash非思考，单次运行）以本后端替换Milvus+ES，写入、计分与REINDEX报错均为0，各cutoff准确率不低于原链路。两次独立抽取的记忆集不同，后续同快照对照未发现稳定后端准确率优势，不能把该端到端分差归因于数据库；本轮池/payload优化只验证时延和召回结果不变。
- 池/payload优化回放：同一558条记忆和152份冻结查询向量，Top200，改前（含已有SQL优化）/仅池/池+全文/Milvus默认Strong+ES四组轮换3轮；每组每指标456次，含授权与unit归并，双路并行，不含embedding、Redis真源复核和融合。openGauss改前→全优化：关键词p50 10.11→6.35ms；并发8双路p50/p95 81.07/258.08→49.61/82.40ms，74.81→117.91QPS；并发16为173.49/297.06→91.14/149.29ms，76.90→107.96QPS。仅池并发8为57.80/91.90ms、105.35QPS，支持连接复用和少一次get分别贡献收益。单请求双路13.34/13.86→13.61/15.29ms，未改善，仍受向量路约13ms约束。并发8测量新建连接763→0，另6轮8并发同步突发84→0；所有10944份OG通道结果ID/分数/顺序完全一致，四组9120次请求零错误、模型调用0。共享主机未隔离、每组456次并发样本较短，仅是当前部署的探索结果，不外推数据库算法性能或新问答准确率。

### FusionStore（`storage/fusion.py` · `FusionProducer` · TOP_NAME=`fusion_store`）

向量·倒排·正排（·图）合一的**另一种存储形态**：同一 id 一行同时承载向量/文本/标量/原始值，一次召回免 join。

| target | 类 | 后端 | 必填参数 | 可选参数（默认） | 形态 | 关键语义 |
|---|---|---|---|---|---|---|
| `memory` | `InMemoryFusionStore` | 进程内 | — | 依赖 `tokenizer`（缺省 `whitespace`） | 向量 + 文本混合 | `search` 一次内做余弦 + 词重叠，按 `vector_weight` 混合（`w*vscore + (1-w)*tscore`），受 `scalar_filters` 约束；分词复用注入 Tokenizer |
| `milvus_graph` | `MilvusGraphFusionStore` | Milvus（向量+正排）+ nano-graphrag（图） | `uri`、`working_dir`、`dim`（回退 `embedder_dim`） | `collection`(`agent_memory_fusion`)/`metric_type`(`COSINE`)/`namespace_prefix`/`link_field`(`links`)/`neighbor_depth`(1)/`neighbor_decay`(0.5)/`neighbor_relation`(`linked`) | **向量 → 图** | 写入：每条 `FusionRecord` 的向量/标量/文本/value 落 Milvus（value base64 进 metadata），同时作为节点 upsert 进图，`scalars[link_field]` 声明邻居建边（图侧 upsert，幂等、不走严格 CRUD）；检索：先 Milvus ANN 召回种子，再沿图扩展邻居（最多 `neighbor_depth` 跳，邻居分 `seed.score * decay**hop`），种子向量分覆盖其衰减分，合并去重降序——**结果条数可超 `top_k`**；未用 `FusionQuery.text`/`vector_weight`（文本仅存供 get 回读，不做 BM25） |

> `milvus_graph` 内部复用 `MilvusVectorStore`（继承其 scope 隔离/冲突/缺失语义）与 nano-graphrag `NetworkXStorage`（每 scope 一 namespace）。其配置工厂同样预加载 `pymilvus`，图依赖仍惰性加载。

### GraphStore（`storage/graph.py` · `GraphProducer` · TOP_NAME=`graph_store`）

属性图：节点/边 CRUD + 邻域遍历 + `seed_ids`（按关键词在节点 `content` 属性子串命中找种子，供图召回在「无 query 起点」时定位起点）。

| target | 类 | 后端 | 必填参数 | 可选参数（默认） | 隔离 | 关键语义 |
|---|---|---|---|---|---|---|
| `memory` | `InMemoryGraphStore` | 进程内邻接表 | — | — | scope 折五段命名空间键 | 节点/边按 id 隔离存；`search` 从 `start_id` 无向 BFS 扩展（按 `depth` 跳、可选 `relation` 过滤、`limit` 截断）；删节点连带删关联边；`seed_ids` 属性子串命中 |
| `nano_graphrag` | `NanoGraphRAGGraphStore` | nano-graphrag `NetworkXStorage`（GraphML 持久化） | `working_dir` | `namespace_prefix`(`agent_memory_graph`)/`create_root`(True) | 每 scope 一 namespace（独立 GraphML 文件） | **shim 惰性加载**：直接加载 `nano_graphrag._storage.gdb_networkx`，绕过包 `__init__` 的重依赖（openai/tiktoken/graspologic/dspy/hnswlib/neo4j），仅需 networkx+numpy+tiktoken；async↔sync 经常驻事件循环桥接；`nx.Graph` 单边（非多重图），边逻辑 id 存为属性、按 id 反查 `(u,v)` 定位，同对端点至多一边（再插→冲突）；删除走底层 `_graph`（`NetworkXStorage` 无删除） |

### FSStore（`storage/fs.py` · `FsProducer` · TOP_NAME=`fs_store`）

原模态资产/原始负载二进制存储（`MemoryUnit.assets` 指向的图片/音频/原件）：`insert` 返回规范引用 `ref`，后续 `(scope, ref)` 寻址 get/stat/delete。

| target | 类 | 后端 | 必填参数 | 可选参数（默认） | 隔离 | 关键语义 |
|---|---|---|---|---|---|---|
| `memory` | `InMemoryFSStore` | 进程内 bytes | — | — | `ref = fs://org/space/user/agent/session/key` | `insert` 读流落库、返回 ref；`get` 返回 `BytesIO`；`stat` 给 size/时间，content_type 固定 `application/octet-stream` |
| `local` | `LocalFSStore` | 本地文件系统 | `root` | `create_root`(True) | `root/<scope 五段>/<ref>` | `ref`=相对 scope 子目录的逻辑路径（`insert` 的 `key` 即 ref）；**阻断目录穿越**（`ref` 逃出 scope root → `ValidationError`）；`delete` 幂等（`missing_ok`）；`stat` 经 `mimetypes` 猜 content_type |

---

## 拒绝的方案

- **`import nano_graphrag` 直接用其图存储**：被拒。包 `__init__` 急切拉起整条 GraphRAG 流水线（openai/tiktoken/graspologic/dspy/hnswlib/neo4j），在新版 Python 上多无法构建。改用 `PathFinder` + stub 占位，只加载 `_storage.gdb_networkx` 子模块。
- **重依赖后端缺失即 import 失败 / 连坐默认实现**：被拒。将实现注册与三方依赖加载分开——未装 redis/pymilvus/es/nano-graphrag 仍可 `import jiuwen_memory.storage` 并完成工厂注册；配置选中 ES 全文/实体、Milvus 向量或 `milvus_graph` 融合时，ES/Milvus 依赖在装配期加载，缺失或原生库加载失败即抛 `BackendError`。其他后端及直接构造 Store 保留惰性导入；可选后端在 `jiuwen_memory/storage/*_impl/__init__.py` 用 `try/except ImportError` 包裹，互不连坐。
- **必填连接参数（url/uri/hosts/root/working_dir）惰性校验**：被拒。改为 `Factory.require_param` 在 **build 阶段**即报错，而非拖到首次连接才暴露。
- **Milvus 默认 Bounded 一致性**：被拒。记忆库需读己之写，固定 `consistency_level="Strong"`，让 get/search 立刻看到刚写入/删除的结果。
- **ES `metadata.*` 走默认 text 映射**：被拒。text 分析器拆词小写化会让 `"Red Hat"` 之类等值/集合过滤匹配不上；改用 dynamic_template 把 metadata 字符串映射为 keyword，数值/布尔仍动态推断以支持 range。
- **`mget` 返回 `dict[str, bytes]`（缺失 key 省略）**：被拒。`dict` 天然去重（重复 key 只占一项），与 Redis `MGET` 的位置返回不匹配——Redis 实现需把位置列表再转 `dict`，丢失「重复 key 各位置独立」的能力。改用 `list[bytes]` 位置对应：与 Redis `MGET` 同形、零转换，且显式表达「不去重」契约。
- **`mget` 内部做去重**：被拒。`mget` 是通用批量点读原语，去重是调用方语义（不同调用方策略可能不同），混进接口会让契约语义不纯——去重留在调用方（如 `UnitReader.load`），不下沉到 `mget`。
- **`mget` 缺失静默省略（返回 `list[bytes | None]`、缺失位 `None`）**：被拒。这会让 `mget` 缺失语义与单条 `get` 分叉——同一事实（key 不存在）在 `get` 报错、在 `mget` 却静默，调用方须记两套规则；且把「索引↔真源短暂不一致」的兜底职责偷偷下沉进存储接口，违背「存储接口语义纯、调用方自担容忍度」。改为缺失即抛 `NotFoundError`（与 `get` 一致），缺失兜底由需要它的调用方自己承担。

---

## 验证

- `pytest tests/unit/storage tests/integration/storage` 全绿（exit 0）。
- 真实后端（redis 落盘已装、milvus@19530 / nano-graphrag fusion 未连通）按现有 integration 约定 **自动 skip**；`redis` lazy-missing 路径在已装 redis 的环境下亦 skip。
- 内存实现（memory/sqlite/local/networkx-shim）在无外部服务下全程可跑，是 CI 的常驻覆盖面。

---

## 已知遗留

- **`milvus_graph` 融合不支持 text/BM25 通道**：`FusionQuery.text` / `vector_weight` 仅 `InMemoryFusionStore` 实现，Milvus 融合形态聚焦「向量→图」，文本只随记录存储供 get 回读。
- **`milvus_graph` update 不移除旧链边**：`update` 走 upsert 追加新边，移除旧链需 `delete + insert`。
- **`InMemoryFulltextStore` 计分非真 BM25**：词重叠比值近似，仅用于离线/测试；持久全文可选 ES、MySQL / MariaDB 或满足上述门禁的 openGauss BM25。
- **openGauss BM25 显式回滚**：主线构建在写入事务显式ROLLBACK后索引需REINDEX；适配器不自动REINDEX、不吞错，恢复需人工重建索引，生产须使用含修复的数据库版本。
- **`nano_graphrag` 单边模型**：同一对端点至多一条边，多重关系无法并存（再插按冲突处理）。
