# F10 — MariaDB 与 MySQL KV 主存储

**日期**：2026-12-01
**影响模块**：storage、deploy

## 适用场景

部署方可用 MariaDB 或 MySQL Community Server 保存记忆字节和分片归属。
`kv_store.<name>.target` 按实际服务器选择 `mariadb` 或 `mysql`。
两个注册名共用 KV 操作、事务和连接池实现，适配各自的数据库方言。
向量和全文端口独立选型。已有 SQLite、Redis 或 PostgreSQL 满足要求时，
替换后端会增加迁移和运维成本。该适配提供可选存储能力；客户容量、可用性与恢复目标需在实际部署验收。
Docker 示例的关键词索引使用 Elasticsearch。

## 接入与行为

安装 `.[deploy]` 或随项目单独安装 `PyMySQL[rsa]>=1.2.4`。使用 PyMySQL 的同步事务接口，
以参数绑定 SQL 实现 TTL、条件替换和迁移分页。该驱动为纯 Python，部署无需编译客户端库。

- `target: mysql` 使用 `mysql://` DSN；`target: mariadb` 保留 `mariadb://` 和
  `mysql://` 两种协议写法。DSN 路径指定目标数据库，默认表为 `agent_memory_kv`。
  可预先在目标库执行 [MariaDB DDL](../../../scripts/mariadb_schema.sql) 或
  [MySQL DDL](../../../scripts/mysql_kv_schema.sql)，然后设置 `auto_create_schema: false`。
  自动建库、建表需要相应 DDL 权限。服务器设置 `lower_case_table_names=0` 时保留库名和表名的大小写。
  设置为 1 或 2 时，请在 DSN 和 `params.table` 使用服务器返回的小写拼写。已有大写配置改用小写即能访问
  同一张表，表和数据无需迁移。连接在任何 DDL 或数据操作前检查拼写；迁移预检对可能折叠的名称先读服务器规则。
  额外的唯一索引必须完整包含五个 scope 维度和 key，以保证不同租户可独立使用相同 key。
- InnoDB 主键由五个 scope 维度和 key 构成。每维最多 120 个字符，key 最多 165 个字符，
  utf8mb4 下共 3060 字节。MariaDB 键列使用 `utf8mb4_nopad_bin`，MySQL 使用
  `utf8mb4_0900_bin`，两者均区分大小写和尾空格。MySQL 脚本将过期时间索引随表创建；
  对已有表重复执行会保留原表，上线前须用 `SHOW CREATE TABLE` 和 `SHOW INDEX` 核对。
  若缺少以 `expires_at` 为首列的普通索引，应由 DBA 补建。
  早期原型表使用 `utf8mb4_bin`。升级前须备份并核查各键列、引擎及完整主键，按新 schema 迁移，
  已被旧排序规则视为相同的键无法由 DDL 还原。
- 并发插入同一键时，UPSERT 获得完整主键的排他锁。事务内新建的行先以过期状态占位，
  随后的条件 UPDATE 写入新值和 TTL，存活行返回冲突。占位行随事务一起提交或回滚。
  更新、CAS 与保留有效期的 compare_exchange 在取锁后的下一条语句检查数据库 UTC 时钟，
  等锁期间过期的记录按缺失处理。条件创建显式写入永久有效期。
- 连接池限制每个实例的连接数。读写 socket 超时默认各 60 秒，可在 DSN 通过正整数
  `read_timeout` 和 `write_timeout` 调整。空闲连接按 `pool_ping_idle_seconds` 探活。陈旧连接上的只读
  操作可重试一次。写事务断连时结果可能未知，调用方应读取持久化状态再决定是否发起新写入。
- `ssl_verify: true` 要求认证数据库证书和主机名，可通过 `ssl_ca_cert` 指定 CA。
  DSN 中的用户名、密码分别按 URL 百分号编码，连接配置不应包含在日志或资源标识中。

## 边界与验证

KV 支持 MariaDB 10.11、11.8 和 MySQL Community Server 8.4 LTS（实测 8.4.13）。
MySQL 的注册范围为 KV；混合部署可沿用 Milvus 或 pgvector 向量索引。
`MEDIUMBLOB` 单值最多 16,777,215 字节，实际单次写入还受转义后的 SQL 包和服务端
`max_allowed_packet` 限制。用作隐私存储时，必须让 `max_state_bytes` 适配实际写入上限。
过期记录的物理清理可由运维定期执行，清理条件见 MariaDB 建表脚本末尾。

使用独立测试库运行 `pytest tests/integration/storage/test_mariadb_kv_integration.py`。
`KV_TEST_DIALECT=mysql` 或 `KV_TEST_DIALECT=mariadb` 选择相应工厂注册名，
`MARIADB_TEST_DSN` 提供该服务器的测试连接，`MARIADB_TEST_ADMIN_DSN` 额外验证创建数据库。
事务回执丢失通过故障注入验证。客户流量、跨节点故障转移及备份恢复需按交付环境另测。
