# F10 — MariaDB KV 后端

**日期**：2026-11-29
**状态**：已实施
**影响模块**：`jiuwen_memory/storage`（`_mariadb.py` / `kv_impl/mariadb_kv.py` / `kv_impl/__init__.py`），
配套 `pyproject.toml` / `scripts/mariadb_schema.sql` / `deploy/docker/mariadb/`

## 背景与决策

客户环境（含华为系私有部署）存在仅有 MySQL/MariaDB、无法运行 PostgreSQL/pgvector /
Milvus / Elasticsearch 的场景。本特性让 KV 主存储可落 MariaDB，接入方式与 openGauss
后端同型：`_mariadb.py` 方言基座 + `@KvProducer.register("mariadb")` 惰性注册。

**驱动选型**：PyMySQL（`License-Expression: MIT`，纯 Python，免编译，同步接口天然
匹配 Store 同步契约）。拒绝备选：
- *mariadb-connector-python*（LGPL-2.1）——项目在 F05 已为规避 psycopg LGPL 选 asyncpg，
  LGPL 依赖需动态链接豁免论证，不如 MIT 直接；
- *SQLAlchemy 仅用其连接池*——兄弟仓库（agent-runtime / jiuwenswarm）证明 ORM 层对
  契约级 SQL（CAS / 条件写 / 过期复活）是阻碍（swarm 为 checkpoint 专门 patch 了
  upsert 方言翻译）；其池层的 `pool_pre_ping` / 断连失效语义已在本后端池内等价实现
  （空闲超阈值 ping + 2006/2013/4031 操作级幂等重试一次）。

**范围**：`target: mariadb` 收 `mariadb://` 与 `mysql://` 两种 DSN scheme——这是**协议
层事实**（wire protocol），不构成对 MySQL 产品的兼容承诺；KV 在 MySQL 8.x 未验证、
按现状可用、不承诺。向量后端（F11）对非 MariaDB 服务器硬拒绝。

## 核心方案

1. **单事务复活**：`insert` 的「已过期行可复活」语义在**同一事务**内经两语句实现——
   `INSERT` 捕 1062（MariaDB 冲突是语句级回滚、事务继续可用，这点优于 PG 的错误
   中止事务）后跑「仅过期行命中」的条件 `UPDATE`，一次提交、不可分割。
2. **rowcount 语义**：连接强制 `CLIENT.FOUND_ROWS`（匹配行数而非改动行数），值未变
   的条件替换才不会被误判为不匹配；`ConditionalKV` 五操作全部单语句 + rowcount 判定。
3. **存储侧时钟**：TTL 比较/写入统一 `UNIX_TIMESTAMP(NOW(6)) + 0.0`（微秒精度
   epoch 秒），连接建立时 `SET time_zone='+00:00'` 钉死会话时区——多实例写者共享
   同一 DB 时钟，CAS/过期判定不依赖应用机 NTP 一致性（主从架构以单一可写节点为准）。
4. **schema DDL 不用 GET_LOCK**：以 `IF NOT EXISTS` 为主，并发首启竞态按错误码幂等
   消化（1050/1061，同型先例为 agent-runtime 建表竞态清单）；GET_LOCK 是 session 级
   锁，引入连接亲和与超时路径，收益不抵成本。
5. **预存表形状校验**：表已存在时核对 `EXPECTED_SHAPE_COLUMNS`（information_schema），
   缺失预期列显式拒绝写入——否则索引 DDL 会在异形表上以 1072 之类隐晦错误崩掉
   （真库验证阶段实测抓到的 bug），且写入有数据损坏风险。
6. **陈旧连接自愈**：服务器 `wait_timeout` 杀掉的空闲连接以 2006/2013/4031 报错，
   `run_in_transaction` 统一捕获后丢弃连接并**重试一次**（所有操作操作级幂等，含
   复活路径重放）；借出侧配合空闲超阈值 ping（`pool_ping_idle_seconds`，默认 30s，
   0 = 每次都 ping），等价 SQLAlchemy `pool_pre_ping`。
7. **主键三合一**：五维 scope `VARCHAR(120)` + `key VARCHAR(165)` 复合主键（utf8mb4_bin，
   3060/3072 字节）同时承担唯一性、五维点查、层级前缀扫描；表内仅 expires 一个二级
   索引，胖主键的复制成本有界。scope 维 120 字符覆盖企业邮箱主流长度；超限写入显式
   `ValidationError` 并注明「仅 MariaDB 后端限制」（PG 无此限制）。拒绝过 scope_key
   哈希主键方案：层级检索需要 dims 二级索引，代理方案变成两个胖索引，更差。
8. **TLS**：只认 `ssl_verify` / `ssl_ca_cert` 装配参数（`ssl_verify_cert` +
   `ssl_verify_identity` 等价 verify-full）；连接串 `ssl_*` 查询参数一律拒绝
   （PyMySQL 无 URL 自理通道，静默丢弃比拒绝危险）。

## 与 PostgreSQL KV 后端的行为对照

| 方法 | PG 行为 | MariaDB 行为 | 分歧 |
|---|---|---|---|
| `insert`（目标行已过期） | `ON CONFLICT DO UPDATE ... WHERE expired` 单语句复活 | 同事务 INSERT+条件 UPDATE 复活 | 并发 DELETE 抢删窗口：PG 可插入成功，本实现报 Conflict（方向安全：多报冲突、绝不重复） |
| `insert` / `create_if_absent`（目标行存活） | ConflictError | 同 | — |
| `update` / `get` / `mget` / `exists` / `scan` | 过期行按缺失 | 同 | — |
| `remaining_ttl` | 0.0=永久 / None=缺失或已过期 | 同 | — |
| `compare_and_swap` | 成功替换清 expires_at | 同 | — |
| `compare_exchange` | 保留原 expires_at | 同 | — |
| `replace_if_value` / `delete_if_value` / `read_many` | 不做过期过滤（契约字面） | 同 | — |
| `migration_read` / `migration_records` | 有界读 / 分页迭代 | 同（`OCTET_LENGTH` / `LEFT+CHAR_LENGTH` 替代 PG 专有函数） | — |
| 数值过滤比较 | jsonb `::numeric` 精确十进制比较 | JSON 文本 `+ 0.0` 归一 DOUBLE 比较 | DOUBLE 精度（JSON 数值经 Python float 往返，实际无差异场景） |
| 列宽 | 无限制 | scope 维 ≤120 字符、id/key ≤165 字符 | 超限显式报错 |

## 真库验证基线（2026-11-29，MariaDB 11.8.2 容器）

| 事实 | 实测结论 |
|---|---|
| `JSON_TYPE` 枚举 | `STRING` / `INTEGER` / `DOUBLE` / `BOOLEAN` / `ARRAY` / `NULL`——过滤编译器词表命中（防御性含 `UNSIGNED`/`SHORT`） |
| 缺失键语义 | `COALESCE(..., FALSE)` 下 EQ 对缺失键为 FALSE、NE 为 TRUE，对齐 PG 三值逻辑 |
| 1062 事务内行为 | 语句级回滚、事务继续可用——单事务复活的地基成立 |
| TTL | 到期后 get/scan/remaining_ttl 全部按缺失处理 |
| 并发 | 8 线程抢 2 键 `create_if_absent`：恰好 2 胜 6 冲突，无异常泄漏 |
| 测试 | 单测 56(KV)+37(向量) 全绿；全量 `pytest -m unit` 8605 passed / 0 failed；真库集成 22/22 |

## 已知限制与遗留

- **列宽上限**（scope 120 / id 165）：长于限制的 scope 维（如超长 DN）拒绝写入；
  调宽需在 3072 字节预算内重分配。
- **expires 索引为普通索引**（MariaDB 无部分索引），且二级索引内嵌完整复合主键，
  索引体积较大属预期。
- **重试语义的已知分歧**：陈旧连接（2006/2013/4031）后重试一次；若失败发生在
  commit 已成功但响应丢失的窗口，重放会看到行已存在并报 `ConflictError`——即
  「写入其实成功，调用方看到冲突」。方向安全（绝不重复写），但把 `ConflictError`
  解读为「他人先写」的调用方需要知道这一可能。
- **value 列上限 16 MiB**（`MEDIUMBLOB`），且服务端 `max_allowed_packet` 默认
  16 MiB 时有效上限更低（实测 7 MiB 通过、8 MiB 报 1153）。S08 中
  `privacy_store.max_state_bytes` 默认 64 MiB，若用 MariaDB 作 `raw_privacy_store`
  必须同时抬高 `max_allowed_packet` 并确认单个 Scope 状态不超 16 MiB。
- **过期行物理清理**与 PG 后端一致：`scripts/mariadb_schema.sql` 提供运维 SQL 注释，
  由外部调度执行。
- **MySQL 8.x 未验证**；向量能力要求 MariaDB ≥ 11.7（见 F11）。
- 分支存量 33 个 ruff 报错在未触碰文件（release/0.2.2 提交带入），非本特性范围。
