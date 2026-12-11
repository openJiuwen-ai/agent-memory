-- Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
-- Run with the target database selected on MariaDB >= 11.7.
-- Match VECTOR(n) to the configured embedder on every named vector port.
CREATE TABLE IF NOT EXISTS agent_memory_vectors (
    id VARCHAR(165) NOT NULL,
    embedding VECTOR(1024) NOT NULL,
    metadata JSON NOT NULL,
    scope_org VARCHAR(120) NOT NULL DEFAULT '',
    scope_space VARCHAR(120) NOT NULL DEFAULT '',
    scope_user VARCHAR(120) NOT NULL DEFAULT '',
    scope_agent VARCHAR(120) NOT NULL DEFAULT '',
    scope_session VARCHAR(120) NOT NULL DEFAULT '',
    PRIMARY KEY (scope_org, scope_space, scope_user, scope_agent, scope_session, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS agent_memory_vectors_l0 LIKE agent_memory_vectors;
CREATE TABLE IF NOT EXISTS agent_memory_vectors_l1 LIKE agent_memory_vectors;
CREATE TABLE IF NOT EXISTS agent_memory_schema_vectors LIKE agent_memory_vectors;
