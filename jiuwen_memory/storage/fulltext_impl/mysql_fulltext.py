# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MySQL / MariaDB 全文检索：预分词列 + InnoDB 全文索引召回，应用侧按词重叠排序。

两个方言共用同一实现（``target: mysql`` / ``target: mariadb``），差异只在建表
排序规则、全文类型名与元数据谓词 SQL——由 :class:`MySQLStoreBase` 的 ``dialect``
与 :mod:`jiuwen_memory.storage._mysql_filter` 分派。

**为什么需要预分词列。** 两个数据库的 InnoDB 全文索引都按「词」切分，而它们
默认的切词器不认识中文：``innodb_ft_min_token_size`` 默认 3，两字词（汇率、
利率、存款……）会被整类丢弃，实测直接查 ``汇率`` 召回为空。因此在写入前用与
检索侧同一个分词器（默认 jieba）切好词，把空格分隔的 token 写进 ``tokens_text``
列，FULLTEXT 索引建在这一列上。

**两字词规避。** 写入与查询两侧共用同一个 :func:`normalize_tokens` 规范化：
先按 InnoDB 词字符边界切段，再对不足最短词长的 token 末尾补 ``_``，使其成为可
索引的 3 字符词；两侧必须同函数，否则词对不上。MySQL 8.4 与 MariaDB 11.8 实测
行为一致，无须修改服务器参数。

**为什么必须先切段再补字符。** InnoDB 只把下划线与字母/数字当词字符，``%``、``.``、
``#``、``@`` 等都是分隔符（两库实测一致）。``增长 50%`` 经 jieba 切出 ``50%``，
若原样写进索引，``MATCH('50%')`` 的 ``%`` 被当作分隔符后只剩 ``50``，而索引里
存的是 ``50%`` 整段被切出的 ``50``——看似能对上，实际整词长度判定发生在切分之前，
实测 ``MATCH('50%')`` 与 ``MATCH('50')`` 均零召回。带 ``@`` 的 token 还会让布尔
模式解析直接失败（``ERROR 1064``）。切段后 ``50%`` → ``50`` → ``50_``，两侧一致，
这类词才真正可检索。

**为什么不用 MySQL 的 ngram parser。** MySQL 支持 ``WITH PARSER ngram``，但
MariaDB 没有（实测 ``ERROR 1128: Function 'ngram' is not defined``）。为保证同一
份实现覆盖两个方言，这里统一走默认 parser + 预分词；ngram 不是必需能力。

**不是 BM25。** 倒排索引只负责找候选（任一查询词命中）；相关性得分在应用侧
按「命中的文档词数 / 文档总词数」计算，文档词数按规范化后的 token 计。候选集按服务端
相关度倒序截断到 ``candidate_limit`` 条后再重排，因此属于近似 top-k。
"""

from __future__ import annotations

import json
import re
import unicodedata
from typing import TYPE_CHECKING, TypedDict, Unpack

from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.tokenizer import Tokenizer
from jiuwen_memory.common.tokenizer.base import TokenizerProducer
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.storage._mysql import (
    _SCOPE_COLUMNS,
    DUPLICATE_KEY_ERROR,
    ID_MAX_CHARS,
    SCOPE_COLUMN_DEFS,
    MySQLStoreBase,
    _error_code,
    positive_int,
    scope_clause,
    validate_namespace_lengths,
)
from jiuwen_memory.storage._mysql_filter import json_text, search_where
from jiuwen_memory.storage._support import read_ssl_config
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.fulltext import FulltextProducer, FulltextStore
from jiuwen_memory.storage.types import Document, ScoredHit, ScoredID, TextQuery

from .retrieval_stopwords import RETRIEVAL_STOPWORDS

if TYPE_CHECKING:
    from jiuwen_memory.config.config_source import ConfigSource

logger = get_logger(__name__)

#: InnoDB 全文索引的最小 token 长度默认值；短于它的 token 不进索引。
DEFAULT_MIN_TOKEN_SIZE = 3
#: 候选集上限默认值：全文索引按服务端相关度返回的候选行数，应用侧在其上重排。
DEFAULT_CANDIDATE_LIMIT = 1000
_PAD_CHAR = "_"
_JSON_CHECK_DDL = re.compile(
    r'^[ \t]+(?:["`]?metadata["`]? longtext\b|CONSTRAINT\b)[^\r\n]*'
    r' CHECK \(json_valid\((?:`metadata`|"metadata"|metadata)\)\),?$',
    re.IGNORECASE | re.MULTILINE,
)


def _is_word_char(ch: str) -> bool:
    """
    InnoDB 全文索引认作词字符的集合。

    两个库实测一致：只有下划线与 Unicode 字母/数字保留在 token 内，其余字符
    （``@ # . % - / : ' " \\`` 等）一律是分隔符。规范化按这个边界切分，才能让
    应用侧的 token 与倒排索引里的词一一对应。
    """
    return ch == "_" or unicodedata.category(ch).startswith(("L", "N"))


def _word_runs(token: str) -> list[str]:
    """把 token 按 InnoDB 的字符边界切成词段（丢弃分隔符）。"""
    runs: list[str] = []
    current: list[str] = []
    for ch in token:
        if _is_word_char(ch):
            current.append(ch)
        elif current:
            runs.append("".join(current))
            current = []
    if current:
        runs.append("".join(current))
    return runs


def normalize_tokens(tokens: list[str], min_token_size: int) -> list[str]:
    """按 InnoDB 词字符切段，保留有文字或数字的词，并补齐到最短词长。"""
    out: list[str] = []
    for raw in tokens:
        for piece in _word_runs(raw):
            if piece.strip(_PAD_CHAR):
                out.append(piece.ljust(min_token_size, _PAD_CHAR))
    return out


def _index_text(tokens: list[str]) -> str:
    """预分词列的内容：空格分隔的规范化 token。"""
    return " ".join(tokens)


class _ConnectionOptions(TypedDict, total=False):
    table: str
    pool_min_size: int
    pool_max_size: int
    pool_timeout: float
    connect_timeout: int
    pool_ping_idle_seconds: float
    auto_create_schema: bool
    ssl_verify: bool
    ssl_ca_cert: str | None
    config_source: ConfigSource | None
    config_namespace: str
    dialect: str


class MySQLFulltextStore(MySQLStoreBase, FulltextStore):
    """预分词列全文存储：InnoDB FULLTEXT 召回 + 应用侧词重叠排序（mysql / mariadb）。"""

    def __init__(
        self,
        *,
        dsn: str,
        tokenizer: Tokenizer,
        min_token_size: int = DEFAULT_MIN_TOKEN_SIZE,
        candidate_limit: int = DEFAULT_CANDIDATE_LIMIT,
        **options: Unpack[_ConnectionOptions],
    ) -> None:
        self._tokenizer = tokenizer
        self._min_token_size = positive_int(min_token_size, "min_token_size", maximum=16)
        self._stopwords = frozenset(
            normalize_tokens(list(RETRIEVAL_STOPWORDS), self._min_token_size)
        )
        self._candidate_limit = positive_int(
            candidate_limit, "candidate_limit", maximum=100_000
        )
        options.setdefault("table", "agent_memory_fulltext")
        options.setdefault("config_namespace", "fulltext_store")
        options.setdefault("dialect", "mysql")
        super().__init__(dsn=dsn, **options)

    def backend_info(self) -> tuple[str, str | None]:
        if self._dialect == "mariadb":
            return "MariaDBFulltextStore", None
        return "MySQLFulltextStore", None

    # -- 分词 ------------------------------------------------------------------------- #

    def _tokens(self, text: str) -> list[str]:
        """原文 → 规范化 token 列表，保留重复的文档词。"""
        return normalize_tokens(self._tokenizer.tokenize(text), self._min_token_size)

    # -- schema ----------------------------------------------------------------------- #

    def _create_schema_objects(self, cursor) -> None:
        scope_defs = ", ".join(SCOPE_COLUMN_DEFS)
        cursor.execute(
            f"CREATE TABLE IF NOT EXISTS {self._table_ref} ("
            f"id VARCHAR({ID_MAX_CHARS}) NOT NULL, "
            "text LONGTEXT NOT NULL, "
            # tokens_text 存预分词结果，比原文更长（词间空格 + 补齐字符）。TEXT 的
            # 65535 字节在约 2 万汉字处溢出（实测 1406 Data too long），MEDIUMTEXT
            # 给到 16MB，足够任何单条记忆。
            "tokens_text MEDIUMTEXT NOT NULL, "
            "metadata JSON NOT NULL, "
            f"{scope_defs}, "
            "PRIMARY KEY (scope_org, scope_space, scope_user, scope_agent, scope_session, id), "
            "FULLTEXT KEY ft_tokens_text (tokens_text)"
            f") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE={self._collation}"
        )

    EXPECTED_SHAPE_COLUMNS = ("id", "text", "tokens_text", "metadata", *_SCOPE_COLUMNS)
    EXPECTED_PRIMARY_KEY = (*_SCOPE_COLUMNS, "id")

    def _validate_existing_shape(self, cursor) -> None:
        super()._validate_existing_shape(cursor)
        self._validate_unique_indexes(cursor)
        table, names = self._metadata_table()
        cursor.execute(
            "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE, CHARACTER_SET_NAME "
            "FROM information_schema.COLUMNS "
            f"WHERE {table} AND COLUMN_NAME IN ('text', 'tokens_text')",
            names,
        )
        for name, data_type, nullable, charset in cursor.fetchall():
            if charset != "utf8mb4":
                raise ValidationError(f"{name} must use utf8mb4 (found {charset})")
            if name == "text" and (data_type, nullable) != ("longtext", "NO"):
                raise ValidationError("text must be LONGTEXT NOT NULL")
            if name == "tokens_text" and (data_type, nullable) not in {
                ("mediumtext", "NO"), ("longtext", "NO")
            }:
                raise ValidationError("tokens_text must be MEDIUMTEXT or LONGTEXT NOT NULL")
        self._validate_metadata_column(cursor)
        self._validate_fulltext_index(cursor)
        cursor.execute("SELECT @@innodb_ft_min_token_size, @@innodb_ft_max_token_size")
        server_min, server_max = cursor.fetchone()
        if self._min_token_size < server_min:
            raise ValidationError(
                f"min_token_size={self._min_token_size} is below "
                f"innodb_ft_min_token_size={server_min}; align settings before indexing"
            )
        if self._min_token_size > server_max:
            raise ValidationError(
                f"min_token_size={self._min_token_size} exceeds "
                f"innodb_ft_max_token_size={server_max}; align settings before indexing"
            )

    #: metadata 列的 information_schema.DATA_TYPE 白名单，按方言分派：MySQL 的
    #: ``JSON`` 是原生类型（DATA_TYPE='json'），裸 LONGTEXT 报 'longtext' 且不做
    #: 任何 JSON 校验；MariaDB 把 ``JSON`` 实现成 longtext 别名，DATA_TYPE 与裸
    #: LONGTEXT 完全相同，只能再靠 ``json_valid`` 的 CHECK 约束区分。两个方言
    #: 若共用一份白名单，必然有一侧把不校验 JSON 的列误判为合规——实测两种方言
    #: 都会出现「非法值写入成功 → MATCH 仍返回该行 → 带谓词的检索报 3141 / 点查
    #: 抛 JSON 解析错」。
    METADATA_JSON_TYPES = {"mysql": {"json"}, "mariadb": {"longtext"}}

    def _validate_metadata_column(self, cursor) -> None:
        table, names = self._metadata_table()
        cursor.execute(
            "SELECT DATA_TYPE, IS_NULLABLE, CHARACTER_SET_NAME FROM information_schema.COLUMNS "
            f"WHERE {table} AND COLUMN_NAME = 'metadata'",
            names,
        )
        row = cursor.fetchone()
        data_type, nullable = (str(row[0]).lower(), row[1]) if row else ("", "")
        if data_type not in self.METADATA_JSON_TYPES[self._dialect] or nullable != "NO":
            raise ValidationError(
                f"{self._dialect} fulltext metadata requires JSON NOT NULL "
                f"(found {data_type or 'missing'}, nullable={nullable})"
            )
        if self._dialect == "mariadb":
            if row[2] != "utf8mb4":
                raise ValidationError(f"metadata must use utf8mb4 (found {row[2]})")
            self._require_json_valid_check(cursor)

    def _require_json_valid_check(self, cursor) -> None:
        """Inspect the target table DDL, which remains visible with table-level grants."""
        cursor.execute(f"SHOW CREATE TABLE {self._table_ref}")
        ddl = cursor.fetchone()
        if ddl is None or _JSON_CHECK_DDL.search(ddl[1]) is None:
            raise ValidationError(
                "MariaDB fulltext metadata 必须是 JSON 类型（带 json_valid 约束）；"
                "裸 LONGTEXT 不校验 JSON，非法值会让谓词与点查静默失效。"
                f"请用 metadata JSON NOT NULL 重建 {self._database}.{self._table}"
            )

    def _validate_fulltext_index(self, cursor) -> None:
        # 预存表必须有**恰好**覆盖 tokens_text 的全文索引：
        # - 缺失：MATCH 报 1191（Can't find FULLTEXT index），召回恒为空；
        # - 复合（tokens_text, text）：``MATCH(tokens_text)`` 依然报 1191，实测两库一致。
        # 因此只查「存在含 tokens_text 的 FULLTEXT 索引」不够，必须校验列集恰好是
        # {tokens_text}，否则预存表能通过装配、到第一次检索才炸。
        table, names = self._metadata_table()
        cursor.execute(
            "SELECT INDEX_NAME, COLUMN_NAME, SEQ_IN_INDEX FROM information_schema.STATISTICS "
            f"WHERE {table} AND INDEX_TYPE = 'FULLTEXT' ORDER BY INDEX_NAME, SEQ_IN_INDEX",
            names,
        )
        columns: dict[str, list[str]] = {}
        for index, column, _seq in cursor.fetchall():
            columns.setdefault(str(index), []).append(str(column))
        if not any(cols == ["tokens_text"] for cols in columns.values()):
            found = ", ".join(f"{name}{tuple(cols)}" for name, cols in columns.items()) or "无"
            raise ValidationError(
                f"{self._dialect} 表 {self._database}.{self._table} 需要仅覆盖 tokens_text "
                f"单列的 FULLTEXT 索引（现有：{found}）；复合全文索引会让 "
                "MATCH(tokens_text) 报 1191。请为现有表补建单列索引，或换用新表"
            )

    # -- 写入路径 ---------------------------------------------------------------------- #

    @staticmethod
    def _text(value: str) -> str:
        if not isinstance(value, str) or "\0" in value:
            raise ValidationError("MySQL/MariaDB fulltext requires text without NUL")
        return value

    def _write_documents(self, scope: Scope, docs: list[Document], *, update: bool) -> None:
        if not docs:
            return
        ids = [doc.id for doc in docs]
        if len(ids) != len(set(ids)):
            if update:
                raise ValidationError("duplicate document ids in update batch")
            raise ConflictError(entity="document", message="duplicate document ids in insert batch")
        validate_namespace_lengths(scope, ids)
        rows = [
            (
                self._text(doc.text),
                _index_text(self._tokens(doc.text)),
                json_text(doc.metadata),
            )
            for doc in docs
        ]
        scope_sql, scope_params = scope_clause(scope, exact=True)

        def go() -> None:
            with self.transaction() as cursor:
                if update:
                    statement = (
                        f"UPDATE {self._bound_table_ref} "
                        "SET text = %s, tokens_text = %s, metadata = %s "
                        f"WHERE {scope_sql} AND id = %s"
                    )
                    # FOUND_ROWS 由基类连接参数统一开启：值未变时 rowcount 仍是匹配行数。
                    for id_, row in sorted(zip(ids, rows)):
                        cursor.execute(statement, (*row, *scope_params, id_))
                        if cursor.rowcount == 0:
                            raise NotFoundError(entity="document", key=id_)
                else:
                    statement = (
                        f"INSERT INTO {self._bound_table_ref} "
                        "(scope_org, scope_space, scope_user, scope_agent, scope_session, "
                        "id, text, tokens_text, metadata) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
                    )
                    try:
                        cursor.executemany(
                            statement,
                            [
                                (*scope_params, id_, *row)
                                for id_, row in sorted(zip(ids, rows))
                            ],
                        )
                    except Exception as exc:
                        if _error_code(exc) == DUPLICATE_KEY_ERROR:
                            raise ConflictError(
                                entity="document", message="document id already exists"
                            ) from exc
                        raise exc

        self.run_in_transaction(go, action=f"{self._dialect} fulltext write batch")

    def insert(self, scope: Scope, docs: list[Document]) -> None:
        self._write_documents(scope, docs, update=False)

    def update(self, scope: Scope, docs: list[Document]) -> None:
        self._write_documents(scope, docs, update=True)

    # -- 点查 / 删除 -------------------------------------------------------------------- #

    def get(self, scope: Scope, ids: list[str]) -> list[Document]:
        if not ids:
            return []
        scope_sql, scope_params = scope_clause(scope, exact=True)
        placeholders = ", ".join("%s" for _ in ids)
        statement = (
            f"SELECT id, text, metadata FROM {self._bound_table_ref} "
            f"WHERE {scope_sql} AND id IN ({placeholders})"
        )

        def go() -> list[Document]:
            with self.transaction() as cursor:
                cursor.execute(statement, (*scope_params, *ids))
                rows = cursor.fetchall()
            return [
                Document(id=str(row[0]), text=str(row[1]), metadata=json.loads(str(row[2])))
                for row in rows
            ]

        return self.run_in_transaction(go, action=f"{self._dialect} fulltext get", read_only=True)

    def delete(self, scope: Scope, ids: list[str]) -> None:
        if not ids:
            return
        scope_sql, scope_params = scope_clause(scope, exact=True)
        placeholders = ", ".join("%s" for _ in ids)
        statement = (
            f"DELETE FROM {self._bound_table_ref} WHERE {scope_sql} AND id IN ({placeholders})"
        )

        def go() -> None:
            with self.transaction() as cursor:
                cursor.execute(statement, (*scope_params, *ids))

        self.run_in_transaction(go, action=f"{self._dialect} fulltext delete")

    def record_ids_for_units(self, scope: Scope, unit_ids: list[str]) -> dict[str, list[str]]:
        """
        ``UNIT_RECORD_LOOKUP`` 能力实现：按 metadata.unit_id 反查记录 id。

        metadata 为无索引 JSON 列，代价 ∝ scope 行数。
        """
        if not unit_ids:
            return {}
        scope_sql, scope_params = scope_clause(scope, exact=True)
        unit_path = "$." + json.dumps("unit_id")
        unit_ref = "JSON_UNQUOTE(JSON_EXTRACT(metadata, %s))"
        placeholders = ", ".join("%s" for _ in unit_ids)
        statement = (
            f"SELECT id, {unit_ref} FROM {self._bound_table_ref} "
            f"WHERE {scope_sql} AND JSON_TYPE(JSON_EXTRACT(metadata, %s)) = 'STRING' "
            f"AND BINARY {unit_ref} IN ({placeholders})"
        )

        def go() -> dict[str, list[str]]:
            with self.transaction() as cursor:
                cursor.execute(
                    statement, (unit_path, *scope_params, unit_path, unit_path, *unit_ids)
                )
                rows = cursor.fetchall()
            result: dict[str, list[str]] = {}
            for id_, unit_id in rows:
                result.setdefault(str(unit_id), []).append(str(id_))
            return result

        return self.run_in_transaction(
            go, action=f"{self._dialect} fulltext unit lookup", read_only=True
        )

    # -- 检索路径 ----------------------------------------------------------------------- #

    def _search(self, scope: Scope, query: TextQuery, *, metadata: bool) -> list[ScoredHit]:
        top_k = positive_int(query.top_k, "top_k")
        text = self._text(query.text)
        if not text.strip():
            return []
        q_tokens = list(dict.fromkeys(t for t in self._tokens(text) if t not in self._stopwords))
        if not q_tokens:
            return []
        where, where_params = search_where(scope, query.filters, dialect=self._dialect)
        where += " AND MATCH(tokens_text) AGAINST(%s IN BOOLEAN MODE)"
        # 任一查询词命中即为候选（布尔模式默认 OR，与进程内实现一致）。表达式整体
        # 作为参数绑定。normalize_tokens 只输出词字符。
        expression = " ".join(q_tokens)
        where_params.append(expression)
        columns = "id, tokens_text" + (", metadata" if metadata else "")
        statement = (
            f"SELECT {columns} FROM {self._bound_table_ref} WHERE {where} "
            "ORDER BY MATCH(tokens_text) AGAINST(%s IN BOOLEAN MODE) DESC, id ASC, "
            f"{', '.join(_SCOPE_COLUMNS)} LIMIT %s"
        )

        def go() -> list[ScoredHit]:
            with self.transaction() as cursor:
                cursor.execute(statement, (*where_params, expression, self._candidate_limit))
                rows = cursor.fetchall()
            return self._rank(q_tokens, rows, top_k=top_k, metadata=metadata)

        return self.run_in_transaction(
            go, action=f"{self._dialect} fulltext search", read_only=True
        )

    @staticmethod
    def _rank(
        q_tokens: list[str], rows: list[tuple], *, top_k: int, metadata: bool
    ) -> list[ScoredHit]:
        """
        应用侧词重叠排序：得分 = 命中的文档词数 / 文档总词数。

        查询侧停用词已在 :meth:`_search` 过滤，分母计入文档中全部规范化后的 token。
        """
        wanted = set(q_tokens)
        scored: list[tuple[float, str, str]] = []
        for row in rows:
            tokens = str(row[1]).split()
            if not tokens:
                continue
            hits = sum(1 for t in tokens if t in wanted)
            if not hits:
                continue
            scored.append((hits / len(tokens), str(row[0]), str(row[2]) if metadata else ""))
        # Stable sort retains the database order for equal application scores and IDs.
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [
            ScoredHit(id=id_, score=score, metadata=json.loads(payload) if metadata else {})
            for score, id_, payload in scored[:top_k]
        ]

    def search(self, scope: Scope, query: TextQuery) -> list[ScoredID]:
        hits = self._search(scope, query, metadata=False)
        return [ScoredID(id=hit.id, score=hit.score) for hit in hits]

    def recall(
        self,
        scope: Scope,
        query: TextQuery,
        output_fields: list[str] | None = None,
    ) -> list[ScoredHit]:
        if any(field != "metadata" for field in output_fields or []):
            logger.info(
                "%s.recall supports only the metadata output field", type(self).__name__
            )
        return self._search(scope, query, metadata="metadata" in (output_fields or []))

    # -- 自描述 ------------------------------------------------------------------------ #

    @staticmethod
    def store_type() -> StoreType:
        return StoreType.FULLTEXT

    @staticmethod
    def capabilities() -> frozenset[StoreCapability]:
        return frozenset(
            {
                StoreCapability.RESOURCE_DESCRIPTOR,
                StoreCapability.SHARD_PREFILTER,
                StoreCapability.UNIT_RECORD_LOOKUP,
            }
        )


@FulltextProducer.register(
    "mysql",
    config_inspectors={"at_rest_locations": lambda config: {"dsn": config.get("dsn")}},
)
@FulltextProducer.register(
    "mariadb",
    config_inspectors={"at_rest_locations": lambda config: {"dsn": config.get("dsn")}},
)
def _build(config):
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    backend = f"{config.target} fulltext"
    ssl = read_ssl_config(config, backend=backend)
    return MySQLFulltextStore(
        dsn=Factory.require_param(config, "dsn", backend=backend),
        dialect=config.target,
        tokenizer=TokenizerProducer.dep(config, default="jieba"),
        ssl_verify=ssl.verify,
        ssl_ca_cert=ssl.ca_cert,
        table=Factory.cfg_get(config, "table", "agent_memory_fulltext"),
        min_token_size=Factory.cfg_get(config, "min_token_size", DEFAULT_MIN_TOKEN_SIZE),
        candidate_limit=Factory.cfg_get(config, "candidate_limit", DEFAULT_CANDIDATE_LIMIT),
        pool_min_size=Factory.cfg_get(config, "pool_min_size", 1),
        pool_max_size=Factory.cfg_get(config, "pool_max_size", 8),
        pool_timeout=Factory.cfg_get(config, "pool_timeout", 30),
        connect_timeout=Factory.cfg_get(config, "connect_timeout", 10),
        pool_ping_idle_seconds=Factory.cfg_get(config, "pool_ping_idle_seconds", 30.0),
        auto_create_schema=Factory.cfg_get(config, "auto_create_schema", True),
        config_source=ConfigSourceProducer.get_cached("default"),
    )
