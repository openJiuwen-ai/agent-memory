# F12 — MySQL KV 主存储与 MariaDB 兼容

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-09 |
| 影响范围 | `jiuwen_memory/storage/`、`pyproject.toml`、`examples/config_template.yml`、`scripts/mysql_kv_schema.sql`、`scripts/mariadb_kv_schema.sql` |
| 测试基线 | MySQL KV 单测 135 项通过。MySQL 8.4.13、MariaDB 11.8.8 与 10.11.20 各通过 74 项集成测试：18 项默认内存实现的公共契约、18 项 SQL target 的公共契约、38 项方言专属；`KV_TEST_REQUIRE_DB=1` 严格模式下无跳过。 |
| Refs | [Issue #416](https://gitcode.com/openJiuwen/agent-memory/issues/416) |

## 背景

现有 KV 端口增加 MySQL Community Server 8.4 LTS 适配，用于保存记忆字节和分片归属，
同时兼容 MariaDB 10.11、11.8。部署方可独立选择向量和全文索引后端。

## 决策

1. **两个配置入口共用一套 KV 实现。** `target: mysql` 接受 `mysql://`；
   `target: mariadb` 接受 `mariadb://`，也兼容 `mysql://`。服务器方言由 `target` 决定。
   两者使用 PyMySQL 驱动，安装 `.[deploy]` 或 `PyMySQL[rsa]>=1.2.4` 即可。
   TLS 校验要求驱动在服务端不支持 TLS 时先于认证拒绝连接，该行为自 1.2.0 引入。
   1.2.4 修复了 MySQL 默认 `caching_sha2_password` 在无 TLS 连接上的完整认证流程。
   [TLS 行为变更](https://github.com/PyMySQL/PyMySQL/pull/1234) · [认证修复](https://github.com/PyMySQL/PyMySQL/pull/1275)
2. **以完整 Scope 和 key 标识一条记录。** InnoDB 主键由五个 Scope 维度和 key 组成。
   MySQL 键列使用 `utf8mb4_0900_bin`，MariaDB 使用 `utf8mb4_nopad_bin`，使大小写或尾空格不同的键可以共存。
   额外的唯一索引也须包含完整主键，否则不同 Scope 使用同一 key 时可能冲突。
3. **按数据库时钟判断过期。** 同键插入先取得排他锁，存活键返回冲突，过期键可重新写入。
   `update`、`compare_and_swap` 和 `compare_exchange` 取锁后检查有效期，等待期间到期的记录按缺失处理。
   `ConditionalKV` 用于分片归属，条件创建写入永久记录。SQL 实现按物理行执行条件创建、替换、删除和批量部分读取，
   所以尚未清理的过期行也参与匹配。替换只修改值，保留原到期时间。
   `mget_partial` 先去重，以一次带 TTL 条件的只读查询取回当前 Scope 内的命中子集，保留空字节串；
   `mget_partial` 与 `read_many` 的 `IN` 列表按 1000 个键分批，参数个数不随调用方批量线性增长。
   `mget` 据此按输入位置还原重复键，缺失或过期即抛 `NotFoundError`；它只做五维精确读取，
   跨会话召回走 `mget_for_recall`（先按 `scope_dims` 下推候选坐标，逐 owner 授权后按精确五维回读明文，
   不经过 `scopes()` 全表枚举）。
   `supports_atomic_batch` 为真：`compare_and_swap_many` 在一个事务内先按完整主键排序逐行加锁并校验，
   任一项不匹配即整批回滚（`ConflictError` 转 `False`），全部匹配后才统一写入；
   `expected=None` 要求缺席或已过期，过期行就地复活。
   `scan_prefix` 用 `LEFT(key, CHAR_LENGTH(prefix))` 做字面前缀匹配并带 `LIMIT`，不物化其余值。
   `renew_leases` 先取一次存储端时钟，再把该时刻作为绑定参数传进判活与延长两条语句
   （`GREATEST(expires_at, %s + ttl)`）——两处共用同一基准，不存在判活通过而延长落空的窗口；
   已过期行不复活、永久记录按 `LOST` 返回；事务按剩余期限收紧 `innodb_lock_wait_timeout`，
   退出后恢复原值，避免后台批次等锁吃掉整轮预算。
   `supports_remaining_ttl` 为真：缺失与过期都返回 `None`，不再与「未实现」混淆。
4. **支持 DBA 预建表和应用自动建表。** DSN 路径指定目标数据库，默认表名为 `agent_memory_kv`。
   DBA 可执行对应方言的建表脚本，再为应用账号授予 `SELECT`、`INSERT`、`UPDATE`、`DELETE` 权限；
   启用自动建库、建表则需要相应 DDL 权限。`lower_case_table_names=0` 时保留库名和表名的大小写，
   模式 1 或 2 下使用服务器的小写拼写。迁移前先核对可能指向同一物理表的名称。
   [MySQL DDL](../../../scripts/mysql_kv_schema.sql) · [MariaDB DDL](../../../scripts/mariadb_kv_schema.sql)
5. **连接按实例管理。** `pool_ping_idle_seconds` 控制空闲探活，DSN 中的 `read_timeout` 和
   `write_timeout` 默认为 60 秒。陈旧连接上的只读操作可重试一次；写事务断连后应先读回持久化状态。
   后台摄入监控通过 `kv_call_timeout` 给出的预算在事务入口折算成绝对期限，同时收紧取连接槽位、
   `innodb_lock_wait_timeout` 和套接字收发等待，事务退出前复原驱动配置——与 PostgreSQL 的
   逐调用预算同口径；前台调用没有该预算，保留部署方配置。
   启用 TLS 校验时同时设置 `ssl_verify: true` 和 `ssl_ca_cert`。装配时拒绝只设置其中一项的配置，
   驱动使用指定 CA 校验服务端证书和主机名。
   DSN 中的用户名和密码按 URL 百分号编码，资源标识和日志应排除凭据。
6. **健康检查读取绑定表。** 每次 `health()` 都对当前表的必要列执行零行查询，验证表、列与读取权限。
   已建池后表或列失效、读取权限撤销均报告 `HealthCheckError`。新池初始化仍校验表形状和主键。
   零行查询的覆盖范围限于读取路径，写权限由实际写入验证。
7. **声明受限后端的键宽上限。** `auxiliary_key_max_chars = 165` 与 `ID_MAX_CHARS` 一致，
   供上层生成 Schema 属性反向索引等辅助键时按后端上限自适应，而不是统一按 175 字符生成后被
   `ValidationError` 拒绝。该声明依赖上游按 `auxiliary_key_max_chars` 自适应的 Schema 成员键
   生成逻辑（!652）；在该逻辑合入前本声明不改变现有行为。
8. **协调绑定钉住装配时的物理位置。** `coordination_key` 复用 `migration_identity` 的不透明
   `(kind, digest)`；`bind_coordination` 在 `ContextVar` 里固定装配时的 DSN，
   晚绑定换库期间新旧池并存时后台批次不跟着 active 切走（对齐 PostgreSQL 的 `_bound_dsn`）。
   运行期 DSN 的主机、端口或库名变化一律拒绝：语句目标、资源描述符和分片物理身份去重
   都绑定构造期位置，只放行同位置的凭据轮换。
9. **声明单值物理上限，让容量不匹配在装配期暴露。** `max_value_bytes` 声明为
   `MAX_VALUE_BYTES`（16,777,215 字节）。隐私存储每个完整 Scope 的状态是单个 value，
   `KVPrivacyStore` 装配时比较 `max_state_bytes` 与后端声明，超过即拒绝——默认 64 MiB 落在
   `MEDIUMBLOB` 上原本要等状态长大才报错，那时只能靠调低上限加清理数据补救。
   加密包装从声明值里扣除 ENC1 信封预留，分片路由取各物理存储的最小值。
10. **方言基座持有各后端共用的三件能力。** `MySQLStoreBase` 提供 `_bound_table_ref`
   （表名含 `%` 时的 `%%` 转义）、`_validate_unique_indexes`（非主键唯一索引必须覆盖完整主键）
    和返回小写版本串的 `_validate_server`。MariaDB 向量（!537）按 `super()._validate_server()`
    的返回值判定 `VECTOR` 支持，向量与全文（!586）都调用 `_validate_unique_indexes` 并使用
    `_bound_table_ref`——三件若只落在 KV 子类里，这两个后端一旦丢掉自带的 KV 副本就无法装配。
11. **会话钉 `READ COMMITTED`，缺席键走纯 `INSERT`。** 两种服务器的默认级别都是 REPEATABLE READ，
    `compare_and_swap_many` 第一轮对不存在的行 `FOR UPDATE` 会取间隙锁，而间隙锁彼此兼容：
    两个并发写入各自插入时互相等对方的间隙锁，一方拿到 1213 死锁，而不是契约承诺的 `False`。
    建连时钉 `READ COMMITTED`（与 PostgreSQL 同口径）后不加间隙锁。但只改隔离级别不够：
    第二轮原先的 `ON DUPLICATE KEY UPDATE` 对重复键不报 1062 而是就地改写，真库实测两个写入者
    都返回 `True`、后写的静默覆盖先写的。所以第二轮按第一轮的判定分流——确认缺席的键走纯
    `INSERT`，并发插入由唯一键冲突兜底为 `False`；已加锁的现存行走 `UPDATE`，就地复活或替换。
12. **召回的 owner 跨批去重。** `mget_for_recall` 的授权路径按 1000 个键分批发现 owner 坐标，
    同一个 owner 的键可以落在不同批次里。各批次收齐后按五维坐标去重（`Scope` 不可哈希），
    每个 owner 只授权一次、回读一次。逐批回读会让每个 `(Scope, key)` 重复出现，而下游
    （`composite_domain_store` 的跨会话召回）把重复当成歧义并整条丢弃——一条本该召回的记忆就此消失。
13. **会话变量复原不了的连接直接关闭。** 带期限的事务会收紧 `innodb_lock_wait_timeout` 和套接字
    超时；退出时复原失败（如连接半死）的连接不再回池，否则下一个前台调用会莫名提前报 1205
    或读超时。套接字预算压不进去时记一条告警，不无声降级成只受等锁约束。

已有 HTTP 服务使用预建 MySQL 表时，可将 `MYSQL_DSN` 设为指向目标库的连接串
（如 `mysql://user:pass@host:3306/memory`），再配置默认 KV 端口：

```yaml
memory_api:
  kv_store:
    default:
      target: mysql
      params:
        dsn: "${MYSQL_DSN}"
        auto_create_schema: false
```

单进程联调沿用进程内写锁和默认调度器。启用周期 dreaming 且省略 `lock.dreaming` 时使用 KV 租约；
异常退出后须等待旧租约过期，升级期间保持单实例写入。

## 拒绝的方案

- **两个方言共用一份 DDL。** 两者要求不同的键列排序规则，过期索引的建表语法也有差异。
  分别提供脚本，便于 DBA 核对实际部署的表结构。
- **在 KV 表中预留向量字段。** 向量检索有独立的存储端口和索引要求，本次交付仅覆盖 KV。
- **自动重试断连的写事务。** 提交回执丢失时数据库可能已经提交；直接重放可能重复执行写入。
- **先 `INSERT`、捕获 1062 后在同事务内 `UPDATE`。** 重复键错误会让事务在该行上保留共享锁；
  两个事务同时命中同一条已存在的键后各自 `UPDATE`，从共享锁升级到排他锁时一方被回滚（1213）。
  现行写法用 `INSERT ... ON DUPLICATE KEY UPDATE key = key` 在一条语句内取得排他锁，
  后到的事务等待先到的事务提交。
- **只钉 `READ COMMITTED`，第二轮沿用 `ON DUPLICATE KEY UPDATE`。** 死锁确实消失，但真库实测
  两个并发写入者都返回 `True`，后写的覆盖先写的。原 REPEATABLE READ 下的 1213 死锁反而挡住了
  这次覆盖，所以隔离级别与写入语句必须一起改。
- **保留 REPEATABLE READ，把 1213 映射成 `False`。** 不丢数据，但等于用死锁检测做并发控制：
  每一对真正并发的缺席键写入都在服务器上留一次死锁回滚，批次越大无谓重试越多；
  且 1213 无法区分「批次冲突」与别的死锁来源。

## 验证

- 单测从两个 target 的生产建池路径验证 `CLIENT.FOUND_ROWS` 到达驱动。提交回执丢失和热池探测异常
  通过故障注入覆盖。`InProcessIngestJobController(kv=..., require_shared=True)` 的能力门禁有独立回归用例，
  锁定 !584 引入的三项声明要求。晚绑定的位置守卫与隐私容量校验各有正反用例：换库/换主机/换端口
  拒绝、同位置凭据轮换放行、`max_state_bytes` 超过 `MEDIUMBLOB` 上限时装配期拒绝。
  基座三件能力各有回归：`_validate_server` 返回小写版本串（向量后端据此判版本）、
  `_validate_unique_indexes` 对「只覆盖 key」和「前缀索引」两种索引均拒绝、
  含 `%` 的表名在基座完成 `%%` 转义。`kv_call_timeout` 用正反用例锁定：预算折算成期限并同时收紧
  取连接、等锁与套接字上限，事务退出后复原；预算比部署方配置更宽时取 `min` 不放宽；
  预算已耗尽时入口直接报 `BackendError`。
  单测入口为 [test_mysql_kv.py](../../../tests/unit/storage/test_mysql_kv.py)。
- [公共契约测试](../../../tests/integration/storage/test_kv_backend_contract.py) 由默认内存实现和所选 SQL
  target 运行同一组断言，通过标准配置装配 `StoreManager` 和 `DomainStore`。用例覆盖基础读写、Scope、
  列表分页、TTL、CAS 与永久归属记录的条件写。`compare_exchange` 用到期时间保留的独立断言。
  mem2.0 新增的可选契约同样由这一组用例覆盖：`compare_and_swap_many` 的整批原子与跨 Scope、
  `renew_leases` 只延长存活租约、`scan_prefix` 的字面前缀与行数上限、`mget_for_recall` 的跨会话候选、
  `coordination_key` 的资源标识。
- MySQL 8.4.13 关闭 TLS 后，使用默认 `caching_sha2_password` 的新连接在 PyMySQL 1.2.3 上认证失败，
  使用 1.2.4 可完成 KV 写入和读回。
- 本轮 rebase 到 `mem2.0` 后在 MariaDB 11.8.8 和 MySQL 8.4.13 上各跑通 72 项（36 项公共契约：
  18 项默认内存实现、18 项 SQL target；36 项方言专属），`KV_TEST_REQUIRE_DB=1` 严格模式下无跳过。
  2026-12-19 在 MariaDB 10.11.20 上用容器复跑，同样 72 项通过、无跳过。
- 2026-12-19 用两个并发事务对照取锁写法，MySQL 8.4.13、MariaDB 11.8.8 与 10.11.20 结果一致：
  两个事务都对同一条已存在的键 `INSERT` 并收到 1062，随后各自 `UPDATE`，一方收到 1213、另一方成功；
  改用 `INSERT ... ON DUPLICATE KEY UPDATE key = key` 后，后到的事务在先到的事务提交前保持等待，
  两方先后完成。
- `kv_call_timeout` 的等锁截断在真库上单独验证：持锁事务占住目标行，后台线程带 0.2 秒预算改同一行，
  调用在 5 秒内失败而不是等满默认的 50 秒 `innodb_lock_wait_timeout`；松开后普通调用恢复正常。
  预算用线程 `initializer` 注入，与 `ingest_job` 给后台线程设预算的方式一致（`ContextVar` 不跨线程继承）。
- 过期与续租语义不再依赖真实计时：到期记录靠 `sleep` 越过短 TTL（时间只会往前走，不存在竞态），
  存活记录给足余量，两侧拆成独立记录。原先 0.6 秒 TTL 配 1.1 秒等待、以及 0.4 秒租约配多次写入，
  在负载下都会让「尚未到期」这条断言变成竞态。修正后双方言各连跑三轮均 72 项通过。
- 回迁时在 MariaDB 11.8.8 上验证了 DBA 预建表、应用账号仅持 DML 权限的 HTTP 链路：
  通过认证入口写入记忆，再由第二个进程在相同 Scope 内按 ID 读回正文。内存索引重启后的检索需另行验证。

- 2026-12-19 复核时在三种服务器上各跑通 74 项（36 项公共契约：18 项默认内存实现、18 项 SQL target；
  38 项方言专属），`KV_TEST_REQUIRE_DB=1` 严格模式下无跳过。新增两项方言用例：池中连接的会话级别为
  `READ-COMMITTED`；两个事务对同一缺席键做 `expected=None` 的批量 CAS，在 `_lock_key` 之后用两方栅栏
  固定时序，结果为一方 `True`、一方 `False`，落盘的是赢家的值。修复前同一用例在三种服务器上都是
  一方 `BackendError(1213)`；只改隔离级别不改写入语句时是两方都 `True`。双方言各连跑 5 轮稳定。
- 单测侧：缺席键的写入语句必须是纯 `INSERT` 且不含 `ON DUPLICATE KEY`，已加锁的现存行走 `UPDATE`；
  1200 个键、单个 owner 跨两批时只授权一次、每个 `(Scope, key)` 只回读一次；隔离级别在建连时钉住，
  早于任何访问业务表的语句；锁等待超时复原失败时连接被关闭而不是归还。

### 双方言真库验证入口

按下表逐行选择独立测试库，每组单独记录实际版本和结果。每组均验证自动建表、DBA 预建表、
只授予 `SELECT` 时的健康检查及撤销该权限的故障报告。普通测试连接需要在隔离库内读写、建表、
修改和删除测试表及建立索引。管理连接需要能创建临时库和测试账号并授予表级权限。

| 测试库 | `KV_TEST_DIALECT` | `MARIADB_TEST_DSN` 和 `MARIADB_TEST_ADMIN_DSN` |
|---|---|---|
| MySQL 8.4 | `mysql` | MySQL 8.4 测试连接和管理连接 |
| MariaDB 10.11 | `mariadb` | MariaDB 10.11 测试连接和管理连接 |
| MariaDB 11.8 | `mariadb` | MariaDB 11.8 测试连接和管理连接 |

为每组导出表中的三个变量后，运行同一条命令：

```bash
KV_TEST_REQUIRE_DB=1 python -m pytest \
  tests/integration/storage/test_kv_backend_contract.py \
  tests/integration/storage/test_mysql_kv_integration.py
```

严格模式缺少任一配置会报错。普通本地运行未配置真库时，SQL 用例显示跳过。早期回迁验证还覆盖过
MySQL `lower_case_table_names=1` 和 MariaDB 11.8.8 的 `ORACLE,STRICT_TRANS_TABLES` 模式。

## 已知遗留

- utf8mb4 下复合键最长 3060 字节，每个 Scope 维度最多 120 个字符，key 最多 165 个字符。
  空间所有者索引和 dreaming 生成的复合键可能先达到上限，接入前须用实际标识验证。
- `MEDIUMBLOB` 单值上限为 16,777,215 字节，实际写入还受 SQL 转义和服务端 `max_allowed_packet` 限制。
  上限已由 `max_value_bytes` 声明并在装配期校验隐私状态的 `max_state_bytes`，但服务端
  `max_allowed_packet` 的调低仍需部署方核对，代码不探测。
- 预建脚本重复执行会保留已有表。升级前用 `SHOW CREATE TABLE` 和 `SHOW INDEX` 核对引擎、键列和完整主键；
  缺少以 `expires_at` 为首列的普通索引时由 DBA 补建。早期原型表使用 `utf8mb4_bin`，
  迁移前须备份；已被旧排序规则合并的键无法通过修改 DDL 恢复。
- 过期数据的物理清理由运维调度，清理条件见 MariaDB 建表脚本末尾。实际负载下的性能、跨节点故障转移和备份恢复需在目标部署环境验证。
