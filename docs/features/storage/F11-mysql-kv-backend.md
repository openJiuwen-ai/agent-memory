# F11 — MySQL KV 主存储与 MariaDB 兼容

## 元信息

| 项 | 值 |
|---|---|
| 日期 | 2026-12-09 |
| 影响范围 | `jiuwen_memory/storage/`、`pyproject.toml`、`examples/config_template.yml`、`scripts/mysql_kv_schema.sql`、`scripts/mariadb_kv_schema.sql` |
| 测试基线 | MySQL KV 单测 106 项通过。MySQL 8.4.13、MariaDB 10.11.20 和 11.8.8 各通过 44 项真库测试和 12 项默认内存实现的公共契约测试。 |
| Refs | [Issue #364](https://gitcode.com/openJiuwen/agent-memory/issues/364) |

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
4. **支持 DBA 预建表和应用自动建表。** DSN 路径指定目标数据库，默认表名为 `agent_memory_kv`。
   DBA 可执行对应方言的建表脚本，再为应用账号授予 `SELECT`、`INSERT`、`UPDATE`、`DELETE` 权限；
   启用自动建库、建表则需要相应 DDL 权限。`lower_case_table_names=0` 时保留库名和表名的大小写，
   模式 1 或 2 下使用服务器的小写拼写。迁移前先核对可能指向同一物理表的名称。
   [MySQL DDL](../../../scripts/mysql_kv_schema.sql) · [MariaDB DDL](../../../scripts/mariadb_kv_schema.sql)
5. **连接按实例管理。** `pool_ping_idle_seconds` 控制空闲探活，DSN 中的 `read_timeout` 和
   `write_timeout` 默认为 60 秒。陈旧连接上的只读操作可重试一次；写事务断连后应先读回持久化状态。
   启用 TLS 校验时同时设置 `ssl_verify: true` 和 `ssl_ca_cert`。装配时拒绝只设置其中一项的配置，
   驱动使用指定 CA 校验服务端证书和主机名。
   DSN 中的用户名和密码按 URL 百分号编码，资源标识和日志应排除凭据。
6. **健康检查读取绑定表。** 每次 `health()` 都对当前表的必要列执行零行查询，验证表、列与读取权限。
   已建池后表或列失效、读取权限撤销均报告 `HealthCheckError`。新池初始化仍校验表形状和主键。
   零行查询的覆盖范围限于读取路径，写权限由实际写入验证。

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

## 验证

- 单测从两个 target 的生产建池路径验证 `CLIENT.FOUND_ROWS` 到达驱动。提交回执丢失和热池探测异常
  通过故障注入覆盖。单测入口为 [test_mysql_kv.py](../../../tests/unit/storage/test_mysql_kv.py)。
- [公共契约测试](../../../tests/integration/storage/test_kv_backend_contract.py) 由默认内存实现和所选 SQL
  target 运行同一组断言，通过标准配置装配 `StoreManager` 和 `DomainStore`。用例覆盖基础读写、Scope、
  列表分页、TTL、CAS 与永久归属记录的条件写。`compare_exchange` 用到期时间保留的独立断言。
- MySQL 8.4.13 关闭 TLS 后，使用默认 `caching_sha2_password` 的新连接在 PyMySQL 1.2.3 上认证失败，
  使用 1.2.4 可完成 KV 写入和读回。
- 回迁时在 MariaDB 11.8.8 上验证了 DBA 预建表、应用账号仅持 DML 权限的 HTTP 链路：
  通过认证入口写入记忆，再由第二个进程在相同 Scope 内按 ID 读回正文。内存索引重启后的检索需另行验证。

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
  用作隐私存储时需相应设置 `max_state_bytes`。
- 预建脚本重复执行会保留已有表。升级前用 `SHOW CREATE TABLE` 和 `SHOW INDEX` 核对引擎、键列和完整主键；
  缺少以 `expires_at` 为首列的普通索引时由 DBA 补建。早期原型表使用 `utf8mb4_bin`，
  迁移前须备份；已被旧排序规则合并的键无法通过修改 DDL 恢复。
- 过期数据的物理清理由运维调度，清理条件见 MariaDB 建表脚本末尾。实际负载下的性能、跨节点故障转移和备份恢复需在目标部署环境验证。
