-- Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
-- MySQL Community Server 8.4 KV schema. Select the target database before running.
-- For a custom table name, change the table identifier and configure params.table.
-- Re-running leaves an existing table and its contents intact. To inspect an
-- existing installation, use SHOW CREATE TABLE and SHOW INDEX before migration.
-- The default 16 KiB InnoDB page size supports the 3060-byte composite key.
CREATE TABLE IF NOT EXISTS agent_memory_kv (
    `key` VARCHAR(165) NOT NULL,
    value MEDIUMBLOB NOT NULL,
    expires_at DOUBLE NULL,
    scope_org VARCHAR(120) NOT NULL DEFAULT '',
    scope_space VARCHAR(120) NOT NULL DEFAULT '',
    scope_user VARCHAR(120) NOT NULL DEFAULT '',
    scope_agent VARCHAR(120) NOT NULL DEFAULT '',
    scope_session VARCHAR(120) NOT NULL DEFAULT '',
    PRIMARY KEY (scope_org, scope_space, scope_user, scope_agent, scope_session, `key`),
    KEY agent_memory_kv_expires_idx (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin;
