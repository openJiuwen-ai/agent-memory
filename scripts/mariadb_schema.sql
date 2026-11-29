-- Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
-- Default production schema for the MariaDB KVStore (F10) and MariaDB VectorStore (F11).
-- Copy and adjust this file when database, table names, dimension, or metric differ.
--
-- 部署前提：database 须已存在（Docker 部署由 MARIADB_DATABASE 预建），例如：
--   CREATE DATABASE IF NOT EXISTS agent_memory CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;
--
-- 列宽说明：utf8mb4 下 (5×scope 维 + id/key) 复合主键受 InnoDB 3072 字节索引上限
-- 约束，scope 维 120 字符、id/key 165 字符（合计 3060 字节）；运行时写入超限
-- 会显式报 ValidationError，不做静默截断（仅 MariaDB 后端有此限制）。
-- 表级 utf8mb4_bin 保证 key/scope 的大小写敏感等值语义（默认 utf8mb4_general_ci
-- 大小写不敏感，会破坏与 PostgreSQL 后端的一致行为）。
-- 每张表附带 expires 索引提示：复合主键本身会出现在所有二级索引里，索引体积较大
-- 属预期，勿用 3072 上限推算容量。

CREATE TABLE IF NOT EXISTS agent_memory.agent_memory_kv (
    `key` VARCHAR(165) NOT NULL,
    value MEDIUMBLOB NOT NULL,
    expires_at DOUBLE NULL,
    scope_org VARCHAR(120) NOT NULL DEFAULT '',
    scope_space VARCHAR(120) NOT NULL DEFAULT '',
    scope_user VARCHAR(120) NOT NULL DEFAULT '',
    scope_agent VARCHAR(120) NOT NULL DEFAULT '',
    scope_session VARCHAR(120) NOT NULL DEFAULT '',
    PRIMARY KEY (scope_org, scope_space, scope_user, scope_agent, scope_session, `key`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;

CREATE INDEX IF NOT EXISTS agent_memory_kv_expires_idx
    ON agent_memory.agent_memory_kv (expires_at);

-- Optional maintenance statement; schedule externally if expired-row cleanup is desired.
-- DELETE FROM agent_memory.agent_memory_kv
-- WHERE expires_at IS NOT NULL
--   AND expires_at <= UNIX_TIMESTAMP(NOW(6));
-- ---- F11: MariaDB VectorStore（精确扫描；要求 MariaDB >= 11.7）----
-- embedding 维度按 embedder 实际输出调整；metadata 为 JSON 列（过滤经 JSON_EXTRACT
-- 下推、无索引，代价 ∝ scope 行数）。仅精确扫描，不建 VECTOR INDEX——检索代价
-- ∝ 单 scope 行数（包络与依据见 docs/features/storage/F11-mariadb-vector-backend.md）。

CREATE TABLE IF NOT EXISTS agent_memory.agent_memory_vectors (
    id VARCHAR(165) NOT NULL,
    embedding VECTOR(1024) NOT NULL,
    metadata JSON NOT NULL,
    scope_org VARCHAR(120) NOT NULL DEFAULT '',
    scope_space VARCHAR(120) NOT NULL DEFAULT '',
    scope_user VARCHAR(120) NOT NULL DEFAULT '',
    scope_agent VARCHAR(120) NOT NULL DEFAULT '',
    scope_session VARCHAR(120) NOT NULL DEFAULT '',
    PRIMARY KEY (scope_org, scope_space, scope_user, scope_agent, scope_session, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
