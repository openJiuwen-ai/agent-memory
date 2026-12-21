# F14 — MariaDB 原生向量精确检索

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-21 |
| 影响范围 | `jiuwen_memory/storage/vector_impl/`、`docs/specs/S06-storage.md`、`docs/specs/S08-config.md`、[向量 DDL](../../../scripts/mariadb_vector_schema.sql)、[四端口配置](../../../examples/mariadb-vector.yml) |
| 测试基线 | MariaDB 11.7.2 与 11.8.8 各通过 42 项向量真库集成测试（含 1 项与内存实现的公共契约），`KV_TEST_REQUIRE_DB=1` 严格模式下无跳过；MySQL Community 8.4.13 与 MariaDB 10.11.20 在执行任何 DDL 之前被拒绝。另有跨进程写入与向量召回验证 |
| Refs | [Issue #414](https://gitcode.com/openJiuwen/agent-memory/issues/414)、[MR !537](https://gitcode.com/openJiuwen/agent-memory/merge_requests/537) |

## 背景

项目已支持用 MySQL/MariaDB 保存记忆 KV（见 [KV 后端设计](F12-mysql-kv-backend.md)，由 !536 提供，是本特性的前置）。对于已经部署 MariaDB 11.7+ 且过滤后候选规模可控的场景，团队希望直接用同一个数据库存放向量、不再额外部署独立向量库。

本特性新增 `vector_store` 的 `mariadb` 后端，基于 MariaDB 原生 `VECTOR(dim)` 类型执行精确距离计算与排序。连接池、事务、TLS 与预建表校验复用 !536 的共用 SQL 基座（`_mysql.py`），本特性不携带 KV 代码。KV 与向量端口可独立选型；MySQL 的支持范围仍保持仅 KV。

## 决策

### 1. 选型、版本门禁与度量映射

- 在 `vector_store.<port>` 下配置 `target: mariadb`，通过 `dsn`、`dim` 和 `metric_type` 指定连接、维度与距离度量；连接池、TLS 与事务复用共用 SQL 基座（`_mysql.py`），批量写在同一事务内提交或回滚。
- **运行期只放行同位置的凭据轮换**。向量表的语句目标与资源描述符绑定构造期的主机、端口和库名；`dsn` 晚绑定到不同位置时拒绝并要求重新装配，与 KV 端口同口径。凭据轮换时旧连接池等到在途事务归还后才关闭。
- 向量端口可单独切换为 MariaDB，不影响 KV 选型；若 KV 也使用 MariaDB，需单独配置 `kv_store.default.target: mariadb`。split 装配按大写比较 `metric_type`，省略视为 COSINE，拒绝混用不同度量。
- 建连阶段（执行建库/建表 DDL 之前）校验服务端类型与版本，要求 **MariaDB >= 11.7**，拒绝更低版本和 MySQL。
- 支持两种度量，分数统一映射为“越大越相关”：
  - `COSINE`（默认）：`1 - distance`
  - `L2`：`1 / (1 + distance)`。选 `L2` 时在建连校验阶段实测一次极小/极大值的 `VEC_DISTANCE_EUCLIDEAN`，拦截存在 float32 下溢或溢出缺陷的服务端构建。

| 服务端版本 | `COSINE` | `L2` |
|---|---|---|
| MariaDB 11.7.2 | 支持 | 建连拒绝（原生 L2 极值距离退化为 0） |
| MariaDB 11.8.8 / 11.8.10 | 支持 | 支持 |
| MariaDB 10.11 / MySQL 8.4 | 建库前拒绝（仅支持 KV） | 建库前拒绝（仅支持 KV） |

### 2. 检索、过滤与数据语义

- **Scope 语义**：点查（`get`）、更新（`update`）和删除（`delete`）按完整五维 Scope + `id` 精确匹配，`unit_id` 反查也使用完整五维 Scope；搜索（`search` / `recall`）按有效 Scope 与 metadata 谓词收窄候选后计算距离，按 `distance ASC, id ASC` 与五维 Scope 升序截取 top-k。父范围查询下同一个 `id` 可在多个子 Scope 各有一行且距离相同，排序键带上五维 Scope 后，`LIMIT` 截断由语句决定，不依赖存储引擎的扫描顺序。
- **元数据过滤**：`VectorQuery` 在入口统一规范化过滤树，MariaDB 编译器直接消费规范化结果。字符串比较区分大小写与尾随空格；数值范围比较保留超过 float64 精度的有效位；数组包含（`CONTAINS`）只匹配直接成员且严格区分 JSON 类型（如 `true` ≠ `1`）。
- **命中接口**：沿用 pgvector 的 ID、分数和可选元数据。COSINE 声明 `cosine`，供同批去重复核使用；L2 的距离变换不适用该优化。
- **回带 metadata**：`search` 仅在 `VectorQuery.return_metadata=True` 时回传 metadata；`recall` 仅在 `output_fields` 包含 `"metadata"` 时在同一条 SQL 中查询并返回。
- **字节精度与搬迁重试**：向量以 little-endian float32 原始字节读写，保证精确往返；split 搬迁重试按目标表的 float32 精度和带类型的 JSON 元数据判重，避免类型不同（如 `true` 与 `1`）被误判为同一记录。

### 3. 分表、预建表校验与健康检查

- 默认、L0、L1 和实体四个向量端口各自绑定独立物理表（参见 [四端口配置](../../../examples/mariadb-vector.yml) 和 [向量 DDL](../../../scripts/mariadb_vector_schema.sql)），避免不同端口的同 `id` 互相覆盖。
- `dim` 必须与 embedder 输出维度一致；受 MariaDB 65,535 字节逻辑行宽限制，默认 utf8mb4 表结构支持至 **15,612 维**。
- 无论是否开启 `auto_create_schema`，建池都会校验目标表结构：复合主键覆盖完整五维 Scope + `id`（附加唯一索引同理）、`embedding` 为 `VECTOR(dim) NOT NULL`、`metadata` 为 `JSON NOT NULL` 或带 `CHECK (JSON_VALID(metadata))` 的 `utf8mb4 LONGTEXT NOT NULL`。
- 支持 DBA 预建表（`auto_create_schema: false`）与仅具表级 `SELECT/INSERT/UPDATE/DELETE` 权限的应用账号：当 `information_schema.CHECK_CONSTRAINTS` 不可见时，回退解析 `SHOW CREATE TABLE` 校验列内或具名 `JSON_VALID` 约束。
- `health()` 对绑定表的必要列执行零行查询（`LIMIT 0`）；目标表被删或撤回读权限时抛出 `HealthCheckError`，配置或表结构不合法直接抛出 `ValidationError`。

## 拒绝的方案

- **在 KV 表上追加向量列**：KV 与向量端口的主键粒度和更新生命周期独立，分表可平滑沿用既有 KV 数据，也支持 KV/向量异构部署。
- **默认创建 HNSW 向量索引**：当前聚焦“过滤后精确排序”，引入 ANN 索引会带来召回率、写入开销和过滤下推计划的额外权衡，留待后续按需评估。
- **仅靠版本号判断是否允许 L2**：不同发行版可能把 11.8 的 L2 修复回移到 11.7，只卡版本号容易误杀或漏拦；建连时直接实测极值距离更可靠。

## 验证

- **真库集成测试**（配置 `MARIADB_TEST_DSN` 运行 [向量集成测试](../../../tests/integration/storage/test_mariadb_vector_integration.py)；权限用例另配 `MARIADB_TEST_ADMIN_DSN`，严格模式另设 `KV_TEST_DIALECT=mariadb` 与 `KV_TEST_REQUIRE_DB=1`）：
  - 2026-12-21 收窄为与 pgvector 相同的命中接口，MariaDB 11.7.2 和 11.8.8 各通过 42 项，无跳过。用写入的元数据标记检查同 ID 的稳定截断。
  - 2026-12-19 在 !536 的候选提交之上复跑：MariaDB 11.7.2 与 11.8.8 各通过 **42 项**，严格模式下无跳过，两版各连跑三轮结果一致。42 项全部属于向量集成测试文件自身，含 1 项与内存实现的公共契约；KV 真库用例随 KV 代码归入 !536，不在本特性范围内。MariaDB 10.11.20 与 MySQL Community 8.4.13 上向量后端在执行任何 DDL 之前被拒绝。11.8.10 的 L2 结论来自 2026-12-10 的历史验证，本轮未复跑。
  - 覆盖点：默认内存与 MariaDB 公共契约、Python 独立核算过滤后 top-k 与分数、嵌套过滤单次规范化、数值/数组/类型区分、父 Scope 点操作隔离、多批次冲突整事务回滚、表级读写账号预建表装配与 `health()` 故障探测、split 搬迁重试冲突、同位置凭据轮换下的连接池生命周期、跨位置 DSN 轮换被拒绝、`StoreManager` 装配，以及同 `id` 跨子 Scope 的并列行在截断边界按主键序入选。该并列行用例对补排序键前的语句同样通过（InnoDB 按主键序扫描），它钉住的是行为而非语句；排序键本身由单测断言 SQL 文本。
- **此前跨进程验证**：以 SQLite KV + 离线哈希嵌入 + MariaDB 11.8.8 向量端口运行两个独立进程，进程一经 `MemoryAPI` 写入后退出，进程二重新装配检索，确认全文召回为 0、向量召回命中同一 `id` 并从 SQLite 读回原文。
- **此前精确排序与基准对照**：对 10,000 条 1,024 维 float32 向量以 NumPy float64 核算 COSINE 排序，三版 MariaDB 在无条件与 10% 过滤查询上返回完全一致的 top-5 ID 顺序，分数绝对误差 ≤ `2e-6`。
- **离线单测与静态检查**：覆盖启用配置、L2 建库前拒绝、预建表约束、搬迁重试、健康检查以及元数据过滤编译；凭据轮换的连接池生命周期与跨位置轮换拒绝另有参数化用例（主机、端口、库名三种变化各一）。

## 已知遗留

- **跨会话同 ID**：物理表按五维 Scope 隔离。公共召回接口按 ID 关联，无法区分同名真源时省略候选；过期索引也可能把高分转给另一会话的同名真源。完整归属校验留待公共检索链路统一处理。

- **无向量索引的扫描成本**：精确排序耗时取决于过滤后候选行数、向量维度与并发度（层级查询可能覆盖多个子 Scope）；`COSINE` 检索还会对候选行做一次范数范围过滤以防御预建表残留零向量/极值向量。高并发或大候选集部署前需结合真实负载压测。
- **数值范围与单行大小限制**：float32 量化后向量范数上限为 2⁶³，`COSINE` 下限为 2⁻⁶³；单条向量与 metadata 的编码总大小受服务端 `max_allowed_packet` 约束。
