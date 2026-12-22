# F15 — MySQL / MariaDB 全文检索后端

| 项 | 值 |
| --- | --- |
| 日期 | 2026-12-10 |
| 依赖 | [MySQL 与 MariaDB KV 主存储 !536](https://gitcode.com/openJiuwen/agent-memory/merge_requests/536)，设计见 [F12](F12-mysql-kv-backend.md) |
| 需求 | [全文检索 Issue #415](https://gitcode.com/openJiuwen/agent-memory/issues/415) |

## 背景与取舍

已使用 MySQL 或 MariaDB 的部署需要可以在数据库重启后恢复的关键词索引。
内存全文端口适合单进程临时索引。Elasticsearch 和 openGauss 已提供持久化全文端口，
适用于能够运维对应服务的部署。新增的两个可选 target 让使用这两种关系库的部署复用
现有连接设施。全文索引有独立的写入和重建生命周期，分别配置正文、L0、L1 的表。

两种 target 共享 `MySQLFulltextStore`。连接池、事务、TLS、预建表形状校验以及附加唯一索引检查
由 !536 的共用 SQL 基座提供，本特性只增加全文表；元数据谓词编译在全文一侧独立成 `_mysql_filter.py`，
与 MariaDB 向量端口的 `_mariadb_filter.py` 互不引用。默认使用 jieba，
将短词规范化后存入 `tokens_text` 的 InnoDB 单列全文索引。MySQL 的 ngram parser
无法直接复用到 MariaDB，固定使用默认 parser 使两个方言共享写入及查询路径。
预分词列增加了写入开销和存储空间，词长或分词器发生变化时需要回填。

索引按任意查询词命中召回，数据库在候选截断前应用 Scope 和元数据过滤。应用按
命中的文档词数除以文档总词数重排。数据库相关度先截断到 `candidate_limit` 条，
所以候选范围内的排序可能漏掉全量排序的靠前文档。共享表下，数据库相关度仍受
表级全文统计影响。相关度相同的候选按 id 和五维 Scope 升序截断；应用重排得分和 id 均相同时保留候选顺序。点查、更新、删除、unit ID 反查精确匹配五维 Scope。检索遵循
公共 Scope 规则，省略 session 可以查询同一父范围的子记录。接入鉴权由上层负责。
同一父范围下不同会话的同名记录可以同时命中。`search` 和 `recall` 沿用公共返回类型，
仅凭记录 id 无法区分其所属会话。跨会话归属需要各后端、候选归并和正文回读统一支持。

MySQL 用原生 JSON，MariaDB 用带 JSON 检查的 utf8mb4 LONGTEXT。
JSON 检查只验证格式，无法保证列能保存中文等字符，因此建池时还要检查字符集。MySQL 数组成员使用
`MEMBER OF`，MariaDB 展开顶层数组后按 `JSON_EQUALS` 比较。MariaDB 的数值
等值和范围比较分别依赖 `JSON_EQUALS` 和 `JSON_NORMALIZE`：实测 MariaDB 把 JSON
数字与整数字面量比较时折成整数参与，绝对值小于 1 的正数被截成 0（`1e-320` 与
常规的 `2.2e-308` 均与 `0` 相等），与浮点字面量比较则精确；JSON 值本身不降精度。
两个函数按 JSON 值语义和规范形比较，不经过数值参数。

## 启用与迁移

- 安装 `.[deploy]`，从 [全文配置示例](../../../examples/mysql-mariadb-fulltext.yml)
  设置 `FULLTEXT_DSN`。示例默认选择 MySQL，MariaDB 另设 `FULLTEXT_TARGET=mariadb`。MySQL 的连接基座接受 Community 或 Enterprise 8.4。
- 由管理员执行 [MySQL DDL](../../../scripts/mysql_fulltext_schema.sql) 或
  [MariaDB DDL](../../../scripts/mariadb_fulltext_schema.sql)，再设 `auto_create_schema: false`。
  MariaDB 预建表可使用仅有该表读写权限的应用账号，JSON 检查从该表的 DDL 读取。
- 应用首次连接确认复合主键、附加唯一索引、JSON 约束、`MEDIUMTEXT NOT NULL` 或
  `LONGTEXT NOT NULL` 的 `tokens_text` 及其单列全文索引。正文与词列均须使用 `utf8mb4`。
  正文列 `text` 须与建表脚本一致，使用 `LONGTEXT NOT NULL`，防止定长列丢失尾随空格或窄列无法容纳正文。
  补齐词长默认 3，须位于服务端 `innodb_ft_min_token_size` 和 `innodb_ft_max_token_size` 之间，包含两端。
- DDL 可重跑，缺索引的老表会被拒绝接管。词列已有正确数据时，可补单列全文索引。
  从其他后端切换、改变分词器或词长时，需要从记忆真源回填新表，再切流量。

## 验证与边界

全文单测依托现有数据库客户端测试替身。隔离真库覆盖短词、Scope、JSON 数组直接
成员、布尔与数值区分、大小写与尾随空格、缺字段及 JSON null 的否定谓词、
嵌套逻辑、跨零数值范围、空 space、更新删除、错误索引、窄词列与词长错配。MariaDB 额外覆盖同名 CHECK
的表级隔离及表级 DML 账号。两库分别校验两列字符集、词长上限和父范围中同分同 ID 记录的次序。集成运行需要 `MYSQL_TEST_DSN` 与 `MARIADB_TEST_DSN`。
表级账户用例还要求 `MARIADB_TEST_ADMIN_DSN` 指向可创建临时用户的独立测试库。

2026-12-19 在 !536 的候选提交之上复跑：以 `--innodb-ft-max-token-size=10` 启动的 MySQL Community 8.4.13 与
MariaDB 11.8.8 上，全文集成测试 56 项全部通过、无跳过（含词长错配被拒绝的两项）；默认参数的两套实例上
54 项通过，上述两项按设计跳过，连跑三轮结果一致。MariaDB 10.11.20 单独运行时 28 项通过、1 项低上限专用
用例按条件跳过，与两库行为一致。全文与示例配置单测 123 项通过。

原始词段超过服务端最大词长时，仍保存在词列中，单查该词无法召回记录。服务端词长参数更改后应按数据库要求重建全文索引。
默认词长补齐会使 `ab` 和 `ab_` 碰撞。InnoDB 停用词及默认最大词长仍会影响索引。
标点切分后的多个词段按 OR 匹配，`3.5` 分成 `3__` 和 `5__`。真实语料上的候选质量、
生产负载和跨后端全量迁移仍待验证。
