-- Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
-- MariaDB 11.8 fulltext schema. Select the target database before running.
-- For a custom table name, change the table identifier and configure params.table.
--
-- 首次连接校验主键列的宽度与排序规则。正文和词列校验类型、非空及 utf8mb4 字符集。
--   id / scope 列 utf8mb4_nopad_bin —— 大小写与尾空格敏感的精确等值（同 KV 端口）
--   metadata 须使用 utf8mb4 并带 json_valid 检查，建议直接使用 JSON NOT NULL
--   tokens_text 列参与 FULLTEXT 索引 —— 存放写入前预分词的空格分隔 token
--
-- FULLTEXT 索引不可省略：端口在首次连接预存表时校验，缺失即拒绝。
-- 端口在写入前用分词器（默认 jieba）切词，不足 innodb_ft_min_token_size
-- （默认 3）的 token 在末尾补 '_' 以进入索引——写入与查询两侧同规则。
-- MariaDB 没有 ngram parser，因此不要尝试 WITH PARSER ngram。
--
-- 重跑保留已有表与数据。升级前用 SHOW CREATE TABLE 与 SHOW INDEX 核对
-- 引擎、主键列序及排序规则、列定义和 FULLTEXT 索引。
CREATE TABLE IF NOT EXISTS agent_memory_fulltext (
    id VARCHAR(165) NOT NULL,
    text LONGTEXT NOT NULL,
    tokens_text MEDIUMTEXT NOT NULL,
    metadata JSON NOT NULL,
    scope_org VARCHAR(120) NOT NULL DEFAULT '',
    scope_space VARCHAR(120) NOT NULL DEFAULT '',
    scope_user VARCHAR(120) NOT NULL DEFAULT '',
    scope_agent VARCHAR(120) NOT NULL DEFAULT '',
    scope_session VARCHAR(120) NOT NULL DEFAULT '',
    PRIMARY KEY (scope_org, scope_space, scope_user, scope_agent, scope_session, id),
    FULLTEXT KEY ft_tokens_text (tokens_text)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin;

CREATE TABLE IF NOT EXISTS agent_memory_fulltext_l0 LIKE agent_memory_fulltext;
CREATE TABLE IF NOT EXISTS agent_memory_fulltext_l1 LIKE agent_memory_fulltext;
