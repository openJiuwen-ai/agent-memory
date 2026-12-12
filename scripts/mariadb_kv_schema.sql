-- Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
-- Default production schema for the MariaDB KVStore.
-- Select the target database first. Customize the table name to match params.table.
--
-- 部署前提：脚本以**目标库为当前库**执行（docker-entrypoint-initdb.d 会选中
-- MARIADB_DATABASE；手工执行请先 `USE <库名>;`）。因此 DDL 不写库名前缀——
-- 写死库名会让 MARIADB_DB 覆盖失效，把表建到错误的库。
--
-- 列宽说明：utf8mb4 下 (5×scope 维 + id/key) 复合主键受 InnoDB 3072 字节索引上限
-- 约束，scope 维 120 字符、id/key 165 字符（合计 3060 字节）；运行时写入超限
-- 会显式报 ValidationError。MySQL KV 的列宽相同，使用 scripts/mysql_kv_schema.sql。
-- 表级 utf8mb4_nopad_bin 保证 key/scope 的大小写敏感等值语义（默认 utf8mb4_general_ci
-- 大小写不敏感，会破坏与 PostgreSQL 后端的一致行为）。
-- 每张表附带 expires 索引提示：复合主键本身会出现在所有二级索引里，索引体积较大
-- 属预期，勿用 3072 上限推算容量。

CREATE TABLE IF NOT EXISTS agent_memory_kv (
    `key` VARCHAR(165) NOT NULL,
    value MEDIUMBLOB NOT NULL,
    expires_at DOUBLE NULL,
    scope_org VARCHAR(120) NOT NULL DEFAULT '',
    scope_space VARCHAR(120) NOT NULL DEFAULT '',
    scope_user VARCHAR(120) NOT NULL DEFAULT '',
    scope_agent VARCHAR(120) NOT NULL DEFAULT '',
    scope_session VARCHAR(120) NOT NULL DEFAULT '',
    PRIMARY KEY (scope_org, scope_space, scope_user, scope_agent, scope_session, `key`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE INDEX IF NOT EXISTS agent_memory_kv_expires_idx
    ON agent_memory_kv (expires_at);

-- Optional maintenance statement; schedule externally if expired-row cleanup is desired.
-- DELETE FROM agent_memory_kv
-- WHERE expires_at IS NOT NULL
--   AND expires_at <= UNIX_TIMESTAMP(NOW(6));
