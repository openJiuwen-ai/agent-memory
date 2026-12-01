# F10 — MariaDB KV 主存储

**日期**：2026-12-01
**影响模块**：storage、deploy

## 适用场景

已有 MariaDB 运维体系、希望复用数据库保存记忆字节和分片归属的部署，可选择
`kv_store.<name>.target: mariadb`。已有 SQLite、Redis 或 PostgreSQL 满足要求时，
替换后端会增加迁移和运维成本。该适配提供可选存储能力；客户容量、可用性与恢复目标需在实际部署验收。
Docker 示例的关键词索引使用 Elasticsearch。

## 接入与行为

安装 `.[deploy]` 或随项目单独安装 `PyMySQL[rsa]>=1.2.4`。使用 PyMySQL 的同步事务接口，
以参数绑定 SQL 实现 TTL、条件替换和迁移分页。该驱动为纯 Python，部署无需编译客户端库。

- 通过 `dsn` 指定目标数据库，默认表为 `agent_memory_kv`。可预先在目标库执行
  [schema](../../../scripts/mariadb_schema.sql) 并设置 `auto_create_schema: false`。
  自动建库、建表需要相应 DDL 权限。首次连接检查已有表形状和主键。
- InnoDB 主键由五个 scope 维度和 key 构成。每维最多 120 个字符，key 最多 165 个字符，
  utf8mb4 下共 3060 字节。键列使用 `utf8mb4_nopad_bin`，从而区分大小写和尾空格。
  早期原型表使用 `utf8mb4_bin`。升级前须备份并核查各键列、引擎及完整主键，按新 schema 迁移，
  已被旧排序规则视为相同的键无法由 DDL 还原。
- 写入存活键返回冲突。过期行在同一事务内通过重复键判断和条件 UPDATE 复活。TTL 以数据库的
  UTC 会话时钟为准。条件写按匹配行数判断，写入相同字节也可成功。
- 连接池限制每个实例的连接数。读写 socket 超时默认各 60 秒，可在 DSN 通过正整数
  `read_timeout` 和 `write_timeout` 调整。空闲连接按 `pool_ping_idle_seconds` 探活。陈旧连接上的只读
  操作可重试一次。写事务断连时结果可能未知，调用方应读取持久化状态再决定是否发起新写入。
- `ssl_verify: true` 要求认证数据库证书和主机名，可通过 `ssl_ca_cert` 指定 CA。
  DSN 中的用户名、密码分别按 URL 百分号编码，连接配置不应包含在日志或资源标识中。

## 边界与验证

验证系列为 MariaDB 10.11 和 11.8。`mysql://` 表示使用相同的连接协议，MySQL 产品兼容性另行验证。
`MEDIUMBLOB` 单值最多 16,777,215 字节，实际单次写入还受转义后的 SQL 包和服务端
`max_allowed_packet` 限制。用作隐私存储时，必须让 `max_state_bytes` 适配实际写入上限。
物理清理过期行可由运维按 schema 文件中的语句调度。

使用独立测试库运行 `pytest tests/integration/storage/test_mariadb_kv_integration.py`。
`MARIADB_TEST_DSN` 启用真库验证，`MARIADB_TEST_ADMIN_DSN` 额外验证创建数据库。
事务回执丢失通过故障注入验证。客户流量、跨节点故障转移及备份恢复需按交付环境另测。
