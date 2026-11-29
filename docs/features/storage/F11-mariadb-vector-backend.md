# F11 — MariaDB 向量后端（精确扫描）

**日期**：2026-11-29
**状态**：已实施
**影响模块**：`jiuwen_memory/storage`（`vector_impl/mariadb_vector.py` / `vector_impl/__init__.py`，
共享基座 `_mariadb.py` 由 F10 落地）

## 背景与定位（经最强反对者重审收敛）

客户环境仅有 MariaDB 时，向量召回需要能落同一套数据库。定位是**中小规模、scope
收窄**的记忆检索——不是大规模 ANN 旗舰路线（memOS 用 Qdrant、OpenViking 自建引擎，
没有产品用单一 OLTP 行存扛大规模向量）。

**代价模型是本特性的存活判据**：每次向量召回都带五维 scope 等值（复合主键最左前缀
强制 planner 先收窄行集），`ORDER BY VEC_DISTANCE_* ... LIMIT` 只对 scope 内行算
距离——代价 ∝ **单 scope 行数**，不是表总行数。记忆系统的天然形态（个人空间 +
L0/L1 分层）使单 scope 现实量级为 10²–10⁴ 行；经验包络 **≤ ~5 万行/单 scope**。

**只做精确扫描，不建 HNSW `VECTOR INDEX`**：本工作负载下索引仅在「表大且 scope
过滤后行集仍大」时有价值（不存在），却引入三个不可控——scope 过滤下索引是否生效
取决于 planner、过滤查询的近似召回损失（索引存储为 int16 量化）、11.8 版本门禁。
精确扫描召回 100%、代价可预期、基线统一 11.7。

## 核心方案

1. **服务器门禁**：`SELECT VERSION()` 单次完成双判定——必须 MariaDB（MySQL 的向量
   语法完全不同：无 `VEC_*` 函数，硬拒绝）且 ≥ 11.7（VECTOR 函数 GA 版）。
2. **float32 字节绑定**：向量经 `struct.pack('<Nf')` 打包为 little-endian float32
   原始字节绑定（MariaDB 官方口径比 `VEC_FromText` 快约 5 倍）；读取用 `VEC_ToText`
   反序列化；校验维度 / 有限性 / float32 范围，COSINE 拒绝零向量（查询与写入同规）。
3. **度量**：仅 `COSINE`（`VEC_DISTANCE_COSINE`，score = 1 − d）与 `L2`
   （`VEC_DISTANCE_EUCLIDEAN`，score = 1/(1 + d)），与 openGauss 后端同口径（高分
   更相关）。MariaDB 无内积距离函数（官方明确不做），`IP` 装配期拒绝。
4. **检索 SQL**：`SELECT id, VEC_DISTANCE_*(embedding, %s) AS distance [, metadata]
   FROM t WHERE <scope+过滤> ORDER BY distance ASC LIMIT %s`——scope 等值全部给定时
   走复合主键前缀；metadata 过滤经共享基座 `compile_mariadb_filter`（JSON_EXTRACT
   系列）在 LIMIT 前下推（S06 铁律 10）。
5. **写入**：预检（scope 内 id 现存查询）+ 多行原子 INSERT（1062 → 整批回滚转
   ConflictError）；update 逐行 UPDATE、缺失 → NotFoundError；单事务整体回滚，
   与 openGauss 后端的批量契约对齐（不使用 advisory 锁，靠事务原子性）。
6. **预存表校验**：`SHOW CREATE TABLE` 解析 `VECTOR(n)` 校验维度；解析失败报错
   **不放行**（防静默错配）；形状校验复用基座 `EXPECTED_SHAPE_COLUMNS`。
7. **能力声明**：`RESOURCE_DESCRIPTOR + SHARD_PREFILTER + UNIT_RECORD_LOOKUP`
   （对齐 openGauss 向量后端）；`score_higher_is_better=True`；强一致（单库事务），
   `insert_for_relocation` / `get_for_relocation` 用基类默认。

## 与 openGauss 向量后端的行为对照

| 维度 | openGauss | MariaDB | 说明 |
|---|---|---|---|
| 索引 | DataVec HNSW（strict_order）或精确排序 | **仅精确扫描** | F11 定位差异，见上文 |
| 度量 | COSINE / L2 / IP | COSINE / L2 | MariaDB 无内积 |
| 分数映射 | 1−d / 1/(1+d) / −d | 1−d / 1/(1+d) | 同口径 |
| 写入绑定 | text + `%s::vector` | float32 字节 | MariaDB 官方推荐路径 |
| 读取 | `embedding::text` | `VEC_ToText` | — |
| 批量契约 | 预检 + advisory 锁 + 单事务 | 预检 + 单事务（无锁） | MariaDB 1062 语句级回滚使锁不必要 |
| metadata 过滤 | jsonb `@>` | `JSON_EXTRACT` 系列 | 语义对齐（缺失键 FALSE / NOT 反转 / 类型化分值） |
| UNIT_RECORD_LOOKUP | `metadata->>'unit_id' = ANY` | `JSON_UNQUOTE(JSON_EXTRACT(...)) IN` | 均为无索引全扫（代价 ∝ scope 行数） |

## 真库验证基线（2026-11-29，MariaDB 11.8.2 容器）

| 事实 | 实测结论 |
|---|---|
| 写入吞吐 | 10k 行（dim=8）多行原子 INSERT = **0.14s** |
| 精确扫描延迟 | 10k 行单 scope、top-5 = **5.0ms**（dim=8；延迟随维度线性增长，1024 维约 ×128，即 ~640ms 量级——**5 万行/1024 维超出建议包络，应换 pgvector/Milvus**） |
| 正确性 | top-k 顺序与暴力计算一致；`VEC_ToText` 往返无损；过滤（EQ metadata）+ 截断语义正确 |
| 版本门禁 | 非 MariaDB 版本串拒绝；< 11.7 拒绝 |

## 已知限制与遗留

- **无 ANN 索引**：表级总量可以很大（scope 收窄使查询代价不变），但单 scope 行数
  超过 ~5 万（1024 维）时应改用 pgvector / Milvus / opengauss 后端。
- **JSON 过滤无索引**：`UNIT_RECORD_LOOKUP` 与 metadata 过滤均为 scope 内全扫，
  分片搬迁规模大时是性能悬崖（openGauss 后端同款特性，契约允许）。
- **VECTOR 维度上限 16000**：与 openGauss 后端同门禁；MariaDB 官方上限以服务器
  实测为准（本验证未探测上限边界）。
- **每表一个 VECTOR INDEX 的限制**与本项目无关（未使用索引）；若未来引入 HNSW
  选项，需重新评估 planner 行为与 11.8 门禁。
