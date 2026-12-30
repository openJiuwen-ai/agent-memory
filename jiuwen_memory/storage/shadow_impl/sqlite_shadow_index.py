"""影子索引的 SQLite + sqlite-vec 实现（支持降级）。

一个 sqlite 文件承载三张主要数据表及辅助表

- ``memory_unit``：全量 + 按 key 查（普通表，``unit_id`` TEXT 主键 + ``unit_json`` BLOB）
- ``memory_fts``：FTS5 倒排表（普通 FTS5 表，自存 token 串），
  靠隐式 ``rowid`` 关联回 ``memory_unit``
- ``memory_vec``：sqlite-vec ``vec0`` 向量表，``rowid`` 与 ``memory_unit`` 对齐

三表同库、同连接、同事务写入，靠 ``unit_id`` / 隐式 ``rowid`` 关联。

**降级机制**：``embedder`` 与 ``sqlite_vec`` 均为可选依赖。

- **完整模式**（embedder 注入 + sqlite_vec 可加载）：三表全建，``insert_units`` 写全量+倒排+向量，
  ``search_fulltext``/``search_vector`` 均可用。
- **降级模式**（embedder 未注入 或 sqlite_vec 不可用）：只建 ``memory_unit`` + ``memory_fts`` 两表，
  跳过 ``memory_vec`` 建表与写入；``search_fulltext`` 正常工作，``search_vector`` 返回空列表
  （不抛错，优雅降级——让上层检索编排照常运行，只是向量召回缺一路）。

连接管理对齐 :class:`~storage.kv_impl.sqlite_kv_store.SQLiteKVStore`。与 KVStore 的差异：
``sqlite_vec`` 是运行时加载扩展，完整模式下 ``_ensure_conn`` 在 ``connect`` 后、建表前
``enable_load_extension(True) + sqlite_vec.load(conn)``，且连接重开时每次都要重新 load
（否则查 vec0 报 ``no such module: vec0``）。已有向量表时，即使缺少 embedder 也尝试加载扩展
以清除失效投影。扩展不可用时，同事务登记待删行号，扩展恢复后先清理再开放连接。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import AbstractContextManager, closing
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from jiuwen_memory.common.embedder.base import Embedder, EmbedderProducer
from jiuwen_memory.common.embedder.embedder_impl.hashing_embedder import HashingEmbedder
from jiuwen_memory.common.errors import ConflictError, NotFoundError, ValidationError
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.time_utils import epoch_ms
from jiuwen_memory.common.tokenizer.base import Tokenizer, TokenizerProducer
from jiuwen_memory.common.type_def import (
    COORDS_KEY,
    MD_FILENAME_KEY,
    MEMORY_CLASS_KEY,
    T_EVENT_UNKNOWN,
    T_INVALID_OPEN,
    FilterClause,
    FilterExpr,
    FilterLogic,
    FilterOp,
    MemoryUnit,
    Scope,
    iter_clauses,
)
from jiuwen_memory.common.type_def.memory import MD_BLOCK_RETIRED_KEY
from jiuwen_memory.common.type_def.memory_codec import dumps, loads
from jiuwen_memory.common.type_def.memory_filter import (
    COLLECTIVE_DOCUMENT_PREFIXES,
    IS_CREDENTIAL_FILTER_FIELD,
    collective_destination_of,
    normalize_is_credential_clause_value,
    normalize_is_credential_value,
)
from jiuwen_memory.common.type_def.scope import (
    HARD_PARTITION_SCOPE_DIMS,
    is_pure_space_scope,
)
from jiuwen_memory.config.encryption import AtRestLocation
from jiuwen_memory.storage._support import SCOPE_DIMS
from jiuwen_memory.storage.base import StoreType
from jiuwen_memory.storage.capability import StoreCapability
from jiuwen_memory.storage.markdown_impl import experience_blocks, profile_document
from jiuwen_memory.storage.markdown_impl._md_path import (
    _FILE_NAME_TO_CLASS,
    COLLECTIVE_DOCUMENT_ROOT,
    is_diary_filename,
    watchdog_path_key,
)
from jiuwen_memory.storage.security import StorageAccessContext
from jiuwen_memory.storage.shadow import DocumentShadowIndex, ProtectedDocument, ShadowIndexProducer
from jiuwen_memory.storage.sync_gate import (
    document_operation,
    open_exclusive_writer_file,
    resource_path_key,
)
from jiuwen_memory.storage.types import ConsolidationMember, ScoredID, TextQuery, VectorQuery

_DEFAULT_PROJECT = ""  # 无 project 时的兜底值：空串=跨项目可见（IN ['', value] 命中）
_DEFAULT_CLASS = (
    "long_term_memory"  # 空/未知 memory_class 兜底 long_term_memory，与 LocalMarkdownStore 口径一致
)
# memory_unit.lifecycle 默认值（= LifecycleState.ACTIVE.value，绝大多数 unit 是 ACTIVE）
_DEFAULT_LIFECYCLE = "active"
_SQLITE_IN_BATCH = 500
_INDEXED_MD_NAMES = "SELECT DISTINCT md_filename FROM memory_unit WHERE md_filename <> ''"
_INSERT_UNOWNED = (
    "INSERT INTO watchdog_unowned_block(md_filename, content_hash) VALUES (?, ?) "
    "ON CONFLICT(md_filename, content_hash) DO NOTHING"
)
_MEMORY_TYPE_SQL = (
    "COALESCE(json_extract(CAST(unit_json AS TEXT), '$.system_metadata.memory_type'), '')"
)
# vec0 向量召回批 1 过采样倍数（post-filter 召回不足兜底，文档记忆根设计 §4.4.3）
_DEFAULT_OVERSAMPLE = 4

# project 作为配置声明的收窄维，coords 折算后以 ``system_metadata.project`` 谓词
# 下推（``IN ["", <value>]``，空串兜底：该维不适用/判否的条目一并命中，见
# ``space_predicates._narrow_predicates``）。召回侧从此谓词取 project 值，
# 而非从 Scope（团队记忆根本不走 scope 字段，文档记忆根设计 §1.2 复用 coords）。
_PROJECT_FILTER_FIELD = "system_metadata.project"

# 召回按 project 过滤单批下推，不再按 category 分批（路径甲：召回只看过滤条件，
# 不用记忆类型判断召回范围）。project 列空串 = 跨项目可见（user_profile 恒落空串，
# 无 coords 的 long_term_memory/daily_memory 兜底空串），带 coords 召回时
# IN ['', value] 一并命中空串行与本项目行。
# category 维度不再在召回 SQL 过滤——若需按类别收窄，上层应通过 query.filters
# 显式传 category 谓词（当前 narrow_dims 未配 category 维，故不收窄）。

# FTS5 MATCH 表达式净化与转义：结巴分词会把 JSON 包裹/标点切成单字符 token，
# 而 { } : " * ^ ( ) 等 FTS5 语法字符裸拼会触发 "fts5: syntax error"。
# 先丢掉纯标点 token（召回无贡献），再对剩余 token 用 FTS5 双引号短语包裹——
# 短语内双引号按 SQLite 文档双写转义（""）。包裹后所有特殊字符均失去语法含义，
# 仅作字面短语匹配，与「OR 连接多个独立 token」语义一致。
_WORD_CHAR_RE = None  # 延迟编译：模块导入时 locale 未稳定


def _has_word_char(token: str) -> bool:
    """token 含字母/数字/汉字才保留——纯标点 token 在 FTS5 表达式里既无召回贡献
    又会触发语法错误。"""
    import re

    global _WORD_CHAR_RE
    if _WORD_CHAR_RE is None:
        _WORD_CHAR_RE = re.compile(r"[A-Za-z0-9一-鿿]")
    return bool(token) and bool(_WORD_CHAR_RE.search(token))


def _build_fts5_phrase(token: str) -> str:
    """把单个 token 包成 FTS5 双引号短语，token 内的双引号按 SQLite 文档双写转义。"""
    escaped = token.replace('"', '""')
    return f'"{escaped}"'


def _try_import_sqlite_vec():
    """尝试导入 sqlite_vec；失败返回 None（降级模式）。"""
    try:
        import sqlite_vec

        return sqlite_vec
    except ImportError:
        logger.warning("sqlite_vec not importable, vector recall disabled (degraded mode)")
        return None


_COLLECTIVE_DESTINATION_SQL = (
    "json_extract(CAST(unit_json AS TEXT), '$.system_metadata.collective_destination')"
)
_COLLECTIVE_PATH_SQL = " OR ".join(
    f"substr(replace(md_filename, char(92), '/'), 1, {len(prefix)}) = '{prefix}'"
    for prefix in COLLECTIVE_DOCUMENT_PREFIXES
)
_COLLECTIVE_SQL = (
    "(json_type(CAST(unit_json AS TEXT), '$.system_metadata.collective_destination') = 'text' "
    f"AND {_COLLECTIVE_DESTINATION_SQL} != '') OR ({_COLLECTIVE_PATH_SQL})"
)
_COLLECTIVE_SHAREABLE_SQL = (
    "CASE json_type(CAST(unit_json AS TEXT), '$.system_metadata.shareable') "
    f"WHEN 'true' THEN CASE WHEN category = 'daily_memory' AND ({_COLLECTIVE_SQL}) "
    "THEN 0 ELSE 1 END WHEN 'false' THEN 0 "
    f"ELSE CASE WHEN {_COLLECTIVE_SQL} THEN 0 ELSE 1 END END"
)
_PRIVATE_SCOPE_INDEX = (
    'CREATE INDEX idx_private_scope ON memory_unit(org, space, "user", agent) '
    f'WHERE {_COLLECTIVE_SHAREABLE_SQL} = 0'
)
_IS_CREDENTIAL_SQL = (
    "CASE "
    "WHEN json_type(CAST(unit_json AS TEXT), '$.system_metadata.is_credential') = 'true' "
    "THEN 'true' "
    "WHEN lower(trim(COALESCE(json_extract(CAST(unit_json AS TEXT), "
    "'$.system_metadata.is_credential'), ''), ' ' || char(9) || char(10) || char(13))) = 'true' "
    "THEN 'true' "
    "ELSE NULL END"
)


def _build_schema(vec_dim: int | None) -> str:
    """生成建表 DDL。

    ``vec_dim`` 为 None 时（降级模式：embedder 未注入或 sqlite_vec 不可用），
    只建 ``memory_unit`` + ``memory_fts`` 两表，跳过 ``memory_vec``——
    降级场景下向量召回缺一路，倒排与全量存储照常。

    ``memory_unit.category`` 列名保留（不改表结构），但 文档记忆根设计 复用 memory_class 后落的
    是 memory_class 值（如 ``daily_memory``），默认值取文档记忆根设计 §2
    兜底 ``long_term_memory``——
    非 F07 原设计的 ``diary``。

    FTS5 ``tokenize``： ``'simple'``（"不二次分词，分词归 jieba 预处理"），
    但当前运行环境的 SQLite 不含 ``simple`` tokenizer（仅 ``unicode61``/``ascii``/``porter``）。
    改用 ``'unicode61'``——写入前已用注入 tokenizer 预分词成空格分隔 token 串，
    unicode61 按空格切分即还原 token，满足"FTS5 只管倒排结构、分词归预处理器"的设计意图
    （见 文档记忆根设计 §4 步骤4 待定项4 修订）。

    FTS5 external content 模式： 用 ``content='memory_unit'`` 关联回 memory_unit
    以「不重复存正文」。但 external content 要求关联表有同名 ``content`` 列，而 memory_unit
    无此列（只有 ``unit_json``），导致任何解析 content 列的查询（含 ``count(*)``/MATCH）报
    ``no such column: T.content``。改用**普通 FTS5 表**（自存 token 串），靠 INSERT 时显式
    给相同 ``rowid`` 与 memory_unit 对齐——代价是 token 串存两份（FTS5 一份 + unit_json 内含
    原 content），但 token 串非原正文体积可控，且消除列名约束的运维负担
    （见 文档记忆根设计 §4 步骤4 修订）。
    """
    ddl = f"""
CREATE TABLE IF NOT EXISTS memory_unit (
    unit_id      TEXT PRIMARY KEY,
    content_hash TEXT,
    md_filename  TEXT,
    project      TEXT NOT NULL DEFAULT '{_DEFAULT_PROJECT}',
    org          TEXT NOT NULL DEFAULT '',
    space        TEXT NOT NULL DEFAULT '',
    "user"       TEXT NOT NULL DEFAULT '',
    agent        TEXT NOT NULL DEFAULT '',
    session      TEXT NOT NULL DEFAULT '',
    category     TEXT NOT NULL DEFAULT '{_DEFAULT_CLASS}',
    lifecycle    TEXT NOT NULL DEFAULT '{_DEFAULT_LIFECYCLE}',
    t_valid      INTEGER,
    t_invalid    INTEGER,
    t_event      INTEGER,
    unit_json    BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS long_term_summary_header (
    document_key TEXT PRIMARY KEY,
    headers_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_content_hash ON memory_unit(content_hash);
CREATE TABLE IF NOT EXISTS protected_document (
    path TEXT PRIMARY KEY,
    snapshot TEXT NOT NULL,
    unit_ids TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS watchdog_unowned_block (
    md_filename TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    PRIMARY KEY (md_filename, content_hash)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS watchdog_pending_reconcile (
    path TEXT PRIMARY KEY
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_md_filename ON memory_unit(md_filename);
CREATE INDEX IF NOT EXISTS idx_project_category ON memory_unit(project, category);
CREATE INDEX IF NOT EXISTS idx_scope ON memory_unit(org, space, "user", agent, session);
CREATE INDEX IF NOT EXISTS idx_memory_type_scope
    ON memory_unit({_MEMORY_TYPE_SQL}, org, space, "user", agent, session);


CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    content,
    tokenize = 'unicode61'
);
"""
    if vec_dim is not None:
        ddl += f"""
CREATE VIRTUAL TABLE IF NOT EXISTS memory_vec USING vec0(
    embedding float[{vec_dim}]
);
"""
    return ddl


_RECALL_SCOPE_DIMS = tuple(dim for dim in SCOPE_DIMS if dim != "session")


def _scope_clause(scope: Scope, dims: tuple[str, ...]) -> tuple[str, list[str]]:
    return " AND " + " AND ".join(f'"{dim}"=?' for dim in dims), [
        getattr(scope, dim) for dim in dims
    ]


def _recall_scope_clause(
    scope: Scope, *, strict_scope: bool = False
) -> tuple[str, list[str]]:
    """构造召回与检索物化的 Scope SQL 过滤子句。

    - ``strict_scope=True``：完整五维严格等值（供写入去重等严格隔离路径，在 top-k 前隔离）。
    - 纯空间 Scope（非空 ``space`` 且 ``KERNEL_COORD_KEYS`` 全空）：
      仅按硬分区维过滤，支持经 PEP 空间级授权后的同项目空间跨主体召回。
    - 其余全部情形（含仅携带 ``session`` 的 Scope）：保持严格四段等值（仅放宽 ``session``），
      杜绝空主体维或仅 ``session`` 绕过空间级授权门控造成跨用户越权。
    """
    if strict_scope:
        return _scope_clause(scope, SCOPE_DIMS)
    if is_pure_space_scope(scope):
        return _scope_clause(scope, HARD_PARTITION_SCOPE_DIMS)
    return _scope_clause(scope, _RECALL_SCOPE_DIMS)


def _epoch_ms(value: datetime | None) -> int | None:
    """datetime → epoch 毫秒；None 保持 None（与 ``memory_filter._epoch_ms`` 同口径）。"""
    return None if value is None else epoch_ms(value)


def _lifecycle_of(unit: MemoryUnit) -> str:
    return unit.lifecycle.value


def _t_valid_of(unit: MemoryUnit) -> int | None:
    return _epoch_ms(unit.temporal.t_valid)


def _t_invalid_of(unit: MemoryUnit) -> int:
    """``t_invalid=None`` → ``T_INVALID_OPEN``，与真源过滤投影对称。"""
    v = _epoch_ms(unit.temporal.t_invalid)
    return T_INVALID_OPEN if v is None else v


def _t_event_of(unit: MemoryUnit) -> int:
    """``t_event=None`` → ``T_EVENT_UNKNOWN``，与真源过滤投影对称。"""
    v = _epoch_ms(unit.temporal.t_event)
    return T_EVENT_UNKNOWN if v is None else v


# 系统前置谓词（build_system_filters 产出）→ memory_unit 投影列映射。
# unit_id/id、lifecycle/t_valid/t_invalid/t_event 与 project 统一经 ``_compile_system_filters``
# 编译成保留 AND/OR 逻辑的 SQL WHERE 片段下推——对齐非文档流程「先排除什么在
# 索引级生效」的前置谓词下推（predicate_builder.build_system_filters），点读后
# ``is_retrieval_candidate`` 仍作纵深防御兜底。
#
# project 走编译路径而非旧平铺集合（已移除的 ``_projects_from_filters``）：旧实现把过滤树里
# 所有 project 谓词值 ``iter_clauses`` 平铺进单一集合（丢 AND/OR），
# 导致「系统收窄 p1 AND 用户过滤 p2）被降级成 OR 并集（p2 越权泄露）。
# 改走编译路径后 project 谓词与 ``_project_col IN ('', value)`` 或 ``project = value``
# 原样编译成 SQL，AND/OR 关系在 SQL 层正确还原。单条
# ``IN ["", value]`` 仍是一条 SQL 同时搜当前 project + 默认 project（不变）。
_SYSTEM_PREDICATE_COLUMNS = {
    "unit_id": "unit_id",
    "id": "unit_id",
    "lifecycle": "lifecycle",
    "t_valid": "t_valid",
    "t_invalid": "t_invalid",
    "t_event": "t_event",
    "system_metadata.project": "project",
    "system_metadata.memory_class": "category",
    "system_metadata.md_filename": "md_filename",
    "system_metadata.collective.project": (
        "COALESCE(json_extract(CAST(unit_json AS TEXT), '$.system_metadata.project'), '')"
    ),
    "system_metadata.collective_destination": f"COALESCE({_COLLECTIVE_DESTINATION_SQL}, '')",
    "system_metadata.collective.team": (
        "COALESCE(json_extract(CAST(unit_json AS TEXT), '$.system_metadata.team'), '')"
    ),
    "system_metadata.collective.group": (
        "COALESCE(json_extract(CAST(unit_json AS TEXT), '$.system_metadata.group'), '')"
    ),
    "system_metadata.collective.shareable": _COLLECTIVE_SHAREABLE_SQL,
    # team 读取单元 JSON，保留既有表结构；缺失值按空串参与过滤，无需新增物理列。
    "system_metadata.team": "COALESCE(json_extract(CAST(unit_json AS TEXT), "
    "'$.system_metadata.team'), '')",
    "system_metadata.is_credential": _IS_CREDENTIAL_SQL,
    "system_metadata.memory_type": _MEMORY_TYPE_SQL,
    # message_role 为可空字符串键（F16）：不套 COALESCE，避免 NE "" / NOT_IN ["", ...] 误杀缺值行
    # 及 EQ "" 捞出无角色行占满 top_k；仅编译 EQ/NE/IN/NOT_IN，NE/NOT_IN 显式补 IS NULL OR。
    "system_metadata.message_role": (
        "json_extract(CAST(unit_json AS TEXT), '$.system_metadata.message_role')"
    ),
}

_NULLABLE_SYSTEM_PREDICATE_FIELDS = frozenset(
    {"system_metadata.message_role", IS_CREDENTIAL_FILTER_FIELD}
)


def _compile_clause(
    col: str,
    op: FilterOp,
    value,
    *,
    nullable_string: bool = False,
) -> tuple[str | None, list]:
    """把单个系统叶子谓词编译成 ``列 op ?``；不可编译的算子返回 None。"""
    if op is FilterOp.EQ:
        return f"{col} = ?", [value]
    if op is FilterOp.NE:
        if nullable_string:
            return f"({col} IS NULL OR {col} != ?)", [value]
        return f"{col} != ?", [value]
    if op is FilterOp.IN:
        if not value:
            # IN 空集恒假（无成员可匹配）。用户可经 system_metadata.project
            # 叶子注入空 IN——不特判会编译成 ``IN ()``，SQLite 语法错误以裸
            # OperationalError 逃逸。
            return "1 = 0", []
        ph = ",".join("?" for _ in value)
        return f"{col} IN ({ph})", list(value)
    if op is FilterOp.NOT_IN:
        if not value:
            # NOT IN 空集恒真（排除空集 = 不排除任何记录）。
            return "1", []
        ph = ",".join("?" for _ in value)
        if nullable_string:
            return f"({col} IS NULL OR {col} NOT IN ({ph}))", list(value)
        return f"{col} NOT IN ({ph})", list(value)
    if nullable_string:
        # 可空字符串列不下推范围算子，避免 SQLite TEXT > INTEGER 亲和性恒真，交后置复核。
        return None, []
    if op is FilterOp.GT:
        return f"{col} > ?", [value]
    if op is FilterOp.GTE:
        return f"{col} >= ?", [value]
    if op is FilterOp.LT:
        return f"{col} < ?", [value]
    if op is FilterOp.LTE:
        return f"{col} <= ?", [value]
    return None, []  # CONTAINS 等对系统字段无意义


def _compile_system_filters(expr) -> tuple[str | None, list]:
    """把系统谓词（unit_id/lifecycle/t_valid/t_invalid/t_event/project）编译成 SQL WHERE 片段。

    递归遍历 ``FilterExpr`` 树：系统字段叶子 → ``列 op ?``；非系统字段叶子（用户
    filters、其他 system_metadata 键）→ 返回 None 表示「该分支无约束」（由点读后
    复核兜底）。AND 组跳过 None child；OR 组任一 child 为 None 则整体放弃（含恒真
    child → 整体恒真，不可下推）。返回 ``(sql, params)``，``sql`` 为 None 表示无
    系统谓词可下推。

    project 走此路径保留 AND/OR 语义（见 ``_SYSTEM_PREDICATE_COLUMNS`` 注释），
    替代已移除的旧 ``_projects_from_filters`` 平铺集合下推——后者把多条 project 谓词
    合并成单一 ``IN (...)`` 丢失逻辑关系，让系统收窄与用户冲突值时的 AND 降级成 OR。
    """
    if expr is None:
        return None, []
    if isinstance(expr, FilterClause):
        col = _SYSTEM_PREDICATE_COLUMNS.get(expr.field)
        if col is None:
            return None, []
        clause_value = normalize_is_credential_clause_value(expr.field, expr.op, expr.value)
        return _compile_clause(
            col,
            expr.op,
            clause_value,
            nullable_string=expr.field in _NULLABLE_SYSTEM_PREDICATE_FIELDS,
        )
    if expr.logic is FilterLogic.AND:
        parts: list[str] = []
        params: list = []
        for child in expr.children:
            c_sql, c_params = _compile_system_filters(child)
            if c_sql is None:
                continue
            parts.append(f"({c_sql})")
            params.extend(c_params)
        if not parts:
            return None, []
        return " AND ".join(parts), params
    if expr.logic is FilterLogic.OR:
        parts = []
        params = []
        for child in expr.children:
            c_sql, c_params = _compile_system_filters(child)
            if c_sql is None:
                return None, []  # OR 组含无约束 child → 整体恒真，放弃下推
            parts.append(f"({c_sql})")
            params.extend(c_params)
        if not parts:
            return None, []
        return " OR ".join(parts), params
    # NOT：build_system_filters 不产生系统 NOT 谓词，放弃下推（点读后复核兜底）。
    return None, []


def _requires_vector_prefilter(
    expr: FilterExpr | None, *, ignore_default_visibility: bool = False,
) -> bool:
    """Keep selective constraints ahead of truncation; team/credential exclusion uses KNN."""
    if expr is None:
        return False
    scoped_fields = {
        "unit_id", "id", "system_metadata.memory_class", "system_metadata.team",
        "system_metadata.is_credential", "system_metadata.md_filename",
        "system_metadata.collective.project", "system_metadata.collective.team",
        "system_metadata.collective.group", "system_metadata.collective.shareable",
        "system_metadata.collective_destination",
        "system_metadata.message_role",
    }
    if isinstance(expr, FilterClause):
        excludes_team = (
            expr.field == "system_metadata.memory_class"
            and expr.op is FilterOp.NE
            and expr.value == "team_memory"
        )
        excludes_credential = (
            expr.field == IS_CREDENTIAL_FILTER_FIELD
            and expr.op is FilterOp.NE
            and normalize_is_credential_value(expr.value) == "true"
        )
        default_visibility = (
            ignore_default_visibility
            and expr.field == "system_metadata.collective.shareable"
            and expr.op is FilterOp.EQ and expr.value is True
        )
        return expr.field in scoped_fields and not (
            excludes_team or excludes_credential or default_visibility
        )
    if expr.logic is FilterLogic.AND:
        return any(
            _requires_vector_prefilter(child, ignore_default_visibility=ignore_default_visibility)
            for child in expr.children
        )
    # OR/NOT can change the meaning of an exclusion; preserve their existing path.
    return any(clause.field in scoped_fields for clause in iter_clauses(expr))


def _ensure_system_columns(conn: sqlite3.Connection) -> None:
    """迁移：旧版 ``memory_unit`` 表缺投影列时补齐。

    文档记忆根设计 实现期 schema 演进——``CREATE TABLE IF NOT EXISTS`` 不会给已存在的旧表加列，
    故用 ``PRAGMA table_info`` 探测 + ``ALTER TABLE ADD COLUMN`` 幂等补齐，不丢已写入
    unit 数据（对比 DROP 重建）。NOT NULL 列须带默认值（SQLite 约束）。

    补齐两类列：
    - lifecycle/t_valid/t_invalid/t_event：文档记忆根设计 初版投影列；
    - org/space/user/agent/session：scope 原生隔离五列（对齐 KV 五段等值 WHERE）。

    旧表迁移**不回填**：旧行 scope 五列落 ``DEFAULT ''``，严格等值下只对空 Scope()
    查询可见——接受此行为（靠看门狗重灌或重建），不回填历史数据。
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(memory_unit)")}
    if "lifecycle" not in cols:
        conn.execute("ALTER TABLE memory_unit ADD COLUMN lifecycle TEXT NOT NULL DEFAULT 'active'")
    if "t_valid" not in cols:
        conn.execute("ALTER TABLE memory_unit ADD COLUMN t_valid INTEGER")
    if "t_invalid" not in cols:
        conn.execute("ALTER TABLE memory_unit ADD COLUMN t_invalid INTEGER")
    if "t_event" not in cols:
        conn.execute("ALTER TABLE memory_unit ADD COLUMN t_event INTEGER")
    # scope 原生隔离五列（对齐 KV）。PRAGMA table_info 返回列名不含引号，探测用裸名 "user"。
    if "org" not in cols:
        conn.execute("ALTER TABLE memory_unit ADD COLUMN org TEXT NOT NULL DEFAULT ''")
    if "space" not in cols:
        conn.execute("ALTER TABLE memory_unit ADD COLUMN space TEXT NOT NULL DEFAULT ''")
    if "user" not in cols:
        conn.execute("ALTER TABLE memory_unit ADD COLUMN \"user\" TEXT NOT NULL DEFAULT ''")
    if "agent" not in cols:
        conn.execute("ALTER TABLE memory_unit ADD COLUMN agent TEXT NOT NULL DEFAULT ''")
    if "session" not in cols:
        conn.execute("ALTER TABLE memory_unit ADD COLUMN session TEXT NOT NULL DEFAULT ''")


def _ordinary_watchdog_path(path: str) -> bool:
    """只迁移普通文档。群体目录的全部日期文件均由专用规则处理。"""
    if path == experience_blocks.DOCUMENT_PATH or profile_document.is_derived_document(path):
        return False
    name = path.rsplit("/", 1)[-1]
    return name in _FILE_NAME_TO_CLASS or (
        is_diary_filename(name) and not path.startswith(f"{COLLECTIVE_DOCUMENT_ROOT}/")
    )


def _ensure_private_scope_index(conn: sqlite3.Connection) -> None:
    def current():
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='idx_private_scope'"
        ).fetchone()
        return " ".join(row[0].split()) if row else ""

    expected = " ".join(_PRIVATE_SCOPE_INDEX.split())
    if current() == expected:
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if current() != expected:
            conn.execute("DROP INDEX IF EXISTS idx_private_scope")
            conn.execute(_PRIVATE_SCOPE_INDEX)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def resolve_shadow_db_path(
    config_source, db_path: str | None, markdown_root: str | None, namespace: str = "shadow_index",
) -> str:
    """索引连接与只读探测共用路径。显式数据库路径优先，否则跟随 Markdown 根目录。"""
    from jiuwen_memory.config.binding import resolve_connection_url

    live = resolve_connection_url(
        config_source, namespace=namespace, field="db_path", fallback=db_path,
    )
    if live:
        return live
    root = resolve_connection_url(
        config_source, namespace="markdown_store", field="root", fallback=markdown_root,
    )
    if root:
        return os.path.join(root, "memory", ".shadow", "shadow.db")
    return db_path or "memory/.shadow/shadow.db"


class SqliteDocumentShadowIndex(DocumentShadowIndex):
    """文档场景影子索引的 SQLite + sqlite-vec 实现（支持降级）。

    构造期注入 ``embedder``（可选）+ ``tokenizer``（必填），``db_path`` 经 ConfigSource
    晚绑定，解析优先级见 :meth:`_resolved_db_path`（显式 ``shadow_index.db_path`` >
    ``markdown_store.root`` 派生 > 构造期 fallback）。连接惰性打开，路径变化则重建
    （不迁移数据）。

    降级判定（``vec_enabled``）：embedder 为 None **或** sqlite_vec 不可导入/load 失败 →
    降级模式，不建 ``memory_vec`` 表、不写向量、``search_vector`` 返回空列表。``vec_enabled``
    依赖运行期 ``sqlite_vec.load`` 结果，在连接首次建立前返回 False（惰性初始化）——
    消费方应在已 ``_ensure_conn`` 的召回/写入路径读取，而非装配期直接探测。
    """

    def __init__(
        self,
        db_path: str | None = None,
        *,
        embedder: Embedder | None = None,
        embedding_space: str | None = None,
        legacy_hashing_space: str | None = None,
        tokenizer: Tokenizer,
        config_source=None,
        config_namespace: str = "shadow_index",
        markdown_root: str | None = None,
    ) -> None:
        self._fallback_db_path = db_path
        self._embedder = embedder
        self._embedding_space = embedding_space
        self._legacy_hashing_space = legacy_hashing_space
        self._tokenizer = tokenizer
        self._config_source = config_source
        self._config_namespace = config_namespace
        # 装配期从 build params 跨 namespace 读到的 markdown_store.root（供 db_path 派生）。
        # 运行时 _resolved_db_path 优先查 config_source 晚绑定的 markdown root，查不到回退此值。
        self._fallback_markdown_root = markdown_root
        self._sqlite_vec = _try_import_sqlite_vec() if embedder is not None else None
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._conn_path: str | None = None
        self._md_aliases: dict[str, list[str]] = {}
        self._md_alias_version: tuple[int, int] | None = None
        self._vec_ext_loaded = False
        self._vec_enabled = False
        self._hashing_verification_failed = False

    def capabilities(self) -> frozenset[StoreCapability]:
        return frozenset({StoreCapability.PROJECT_SHARED_MEMORY})

    # -- 降级判定 ------------------------------------------------------------ #

    @property
    def vec_enabled(self) -> bool:
        """是否可以生成新向量并执行向量召回。历史向量清理独立于该能力。"""
        return self._vec_enabled

    @property
    def supports_strict_scope(self) -> bool:
        """本实现在全文与向量检索中均支持 ``strict_scope=True`` 五维精确隔离。"""
        _ = self
        return True

    # -- 内部 ---------------------------------------------------------------- #

    def store_type(self) -> StoreType:
        return StoreType.DOCUMENT_SHADOW

    def health(self) -> None:
        with self._lock:
            self._ensure_conn().execute("SELECT 1")
        return None

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
                self._conn_path = None

    @property
    def write_lock_key(self) -> str:
        """按实际 SQLite 路径共享锁，独立 :memory: 连接保持实例隔离。"""
        path = self._resolved_db_path()
        if path == ":memory:":
            return super().write_lock_key
        return resource_path_key("sqlite", path)

    def _resolved_db_path(self) -> str:
        return resolve_shadow_db_path(
            self._config_source, self._fallback_db_path, self._fallback_markdown_root,
            self._config_namespace,
        )

    def _ensure_conn(self) -> sqlite3.Connection:
        """按当前 ``db_path`` 惰性打开连接；路径变化则重建。调用方须已持 ``_lock``。

        降级处理：embedder 为 None 或 sqlite_vec 不可用/load 失败时，跳过 vec0 建表与
        向量写入，只建 memory_unit + memory_fts。完整模式下与 SQLiteKVStore 的差异：
        开连接后、建表前必须 ``enable_load_extension(True) + sqlite_vec.load(conn)``，
        且连接重开时每次都要重新 load（否则查 vec0 报 ``no such module: vec0``）。
        默认 db_path 派生自 ``markdown_store.root`` 的 ``{root}/memory/.shadow/shadow.db``；
        连接前需确保父目录存在。
        """
        path = self._resolved_db_path()
        if self._conn is not None and self._conn_path == path:
            return self._conn
        if self._conn is not None:
            self._conn.close()
            self._conn = None
            self._conn_path = None
        parent = os.path.dirname(os.path.abspath(path))
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._vec_enabled = False
        self._hashing_verification_failed = False
        try:
            self._initialize_connection(conn)
        except Exception:
            conn.close()
            raise
        self._conn = conn
        self._conn_path = path
        self._md_alias_version = None
        return conn

    def _initialize_connection(self, conn: sqlite3.Connection) -> None:
        existing_vec = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memory_vec'"
        ).fetchone()
        if self._embedder is None:
            self._sqlite_vec = _try_import_sqlite_vec() if existing_vec else None
        vec_dim = None
        self._vec_ext_loaded = False
        if self._sqlite_vec is not None:
            try:
                conn.enable_load_extension(True)
                self._sqlite_vec.load(conn)
                self._vec_ext_loaded = True
                if self._embedder is not None:
                    vec_dim = self._embedder.dimension()
            except Exception as exc:
                logger.warning(
                    "sqlite_vec load failed, vector recall disabled (degraded mode): %s", exc,
                )
        conn.executescript(_build_schema(vec_dim))
        # 迁移：旧表缺 lifecycle/t_valid/t_invalid/t_event 投影列时幂等补齐
        # （文档记忆根设计实现期演进）。
        _ensure_system_columns(conn)
        _ensure_private_scope_index(conn)
        # Upgrade an existing cursor before the first post-upgrade memory edit.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='profile_input'").fetchone():
            self._upgrade_profile_update_trigger(conn)
        if existing_vec or vec_dim is not None:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS memory_vec_pending_delete(rowid INTEGER PRIMARY KEY)"
            )
            if self._vec_ext_loaded:
                self._drain_pending_vectors(conn)
        self._vec_enabled = vec_dim is not None
        if self._vec_enabled and self._embedding_space:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS memory_vec_space("
                "id INTEGER PRIMARY KEY CHECK(id=1), space TEXT NOT NULL)"
            )

            if self._legacy_hashing_space and existing_vec:
                self._upgrade_hashing_space(conn)

    def _upgrade_hashing_space(self, conn: sqlite3.Connection) -> None:
        """Only relabel legacy vectors after reproducing them with the local encoder."""
        if not isinstance(self._embedder, HashingEmbedder):
            return
        row = conn.execute("SELECT space FROM memory_vec_space WHERE id=1").fetchone()
        if row and row[0] != self._legacy_hashing_space:
            return
        try:
            conn.execute("BEGIN IMMEDIATE")
            current = conn.execute("SELECT space FROM memory_vec_space WHERE id=1").fetchone()
            if current == row and conn.execute("SELECT 1 FROM memory_vec LIMIT 1").fetchone():
                self._verify_hashing_vectors(conn)
            conn.commit()
        except Exception as exc:
            if conn.in_transaction:
                conn.rollback()
            # Do not cache a degraded connection after a transient lock timeout.
            primary_code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if primary_code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            self._hashing_verification_failed = True
            self._vec_enabled = False
            logger.warning(
                "Cannot verify legacy Hashing vectors (%s). Full-text reads only, "
                "inserts and content changes blocked.",
                type(exc).__name__,
            )

    def _verify_hashing_vectors(self, conn: sqlite3.Connection) -> None:
        rows = conn.execute(
            "SELECT m.unit_json, v.embedding FROM memory_vec v "
            "LEFT JOIN memory_unit m ON m.rowid = v.rowid"
        )
        for raw, vector in rows:
            unit = loads(raw) if raw else None
            if unit is None:
                raise ValidationError("Missing document for legacy Hashing vector")
            encoded = self._embedder.embed([self._content_of(unit)])[0]
            if _vec_to_blob(encoded) != vector:
                raise ValidationError("Legacy Hashing vector differs from the configured encoder")
        conn.execute(
            "INSERT OR REPLACE INTO memory_vec_space VALUES (1, ?)", (self._embedding_space,),
        )

    def _check_embedding_space(self, conn: sqlite3.Connection) -> None:
        """Check and claim the encoder in the same transaction as its vector write."""
        if self._hashing_verification_failed:
            raise ValidationError(
                "Cannot verify legacy Hashing vectors. Restore the original encoder "
                "or rebuild the index before adding or editing content."
            )
        if not self.vec_enabled or not self._embedding_space:
            return
        row = conn.execute("SELECT space FROM memory_vec_space WHERE id=1").fetchone()
        if row and row[0] == self._embedding_space:
            return
        if conn.execute("SELECT 1 FROM memory_vec LIMIT 1").fetchone():
            raise ValidationError("Document embedding space differs from the existing index. "
                                  "Restore the previous model or rebuild the index.")
        conn.execute(
            "INSERT OR REPLACE INTO memory_vec_space VALUES (1, ?)", (self._embedding_space,),
        )

    @staticmethod
    def _drain_pending_vectors(conn: sqlite3.Connection) -> None:
        if not conn.execute("SELECT 1 FROM memory_vec_pending_delete LIMIT 1").fetchone():
            return
        # 子查询不占用绑定参数。旧 rowid 可能已被降级期间的新记忆复用。
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM memory_vec WHERE rowid IN "
                "(SELECT rowid FROM memory_vec_pending_delete)"
            )
            conn.execute("DELETE FROM memory_vec_pending_delete")

    def _require_conn(self) -> sqlite3.Connection:
        conn = self._conn
        if conn is None:
            raise RuntimeError("SqliteDocumentShadowIndex connection is not open")
        return conn

    # -- 静态派生 ------------------------------------------------------------ #

    @staticmethod
    def _content_of(unit: MemoryUnit) -> str:
        """取 ``segments[0].content`` 作正文（文档记忆根设计 §11.2/§11.5）。"""
        segs = unit.segments or []
        return segs[0].content if segs else ""

    @staticmethod
    def _content_hash(content: str) -> str:
        """``content`` 整段 sha256，不归一化（文档记忆根设计 §4 步骤4 待定项3，取最简）。"""
        return hashlib.sha256(content.encode("utf-8")).hexdigest()

    @staticmethod
    def _project_of(unit: MemoryUnit) -> str:
        """取 project：显式 ``system_metadata.project``（含显式空串 ``""``）优先，
        缺失时回落 ``coords.project``（router 场景 ``_route`` 回写），空落空串
        （``_DEFAULT_PROJECT``，跨项目可见；文档记忆根设计 §1.2/§3）。与召回侧
        ``_PROJECT_FILTER_FIELD`` 同 key 口径一致——
        召回按 ``system_metadata.project`` 谓词下推，写入侧同此 key 取值。
        """
        metadata = unit.system_metadata or {}
        if (
            metadata.get("memory_type") == "experience"
            or metadata.get(MEMORY_CLASS_KEY) == "user_profile"
        ):
            return _DEFAULT_PROJECT
        if collective_destination_of(metadata) not in ("", "project"):
            return _DEFAULT_PROJECT
        if "project" in metadata and isinstance(metadata["project"], str):
            return metadata["project"].strip()
        coords = metadata.get(COORDS_KEY) or {}
        return coords.get("project") or _DEFAULT_PROJECT

    @staticmethod
    def _sync_project_metadata(unit: MemoryUnit, project: str) -> None:
        """将普通记忆的项目投影回填到元数据，群体记忆保留来源项目。

        投影列取值自 ``system_metadata.project``（agent 抽取路径）或 ``coords.project``
        （watchdog/router 路径，TRANSIENT，``dumps`` 剥除）。二者只在写入瞬间可读；
        ``unit_json`` 若不显式回填 project，watchdog 同步的 unit 读回后 system_metadata
        无 project 键，retrieval 复核 ``memory_filter._field_value`` 返 None、
        ``IN ['', project]`` 判 False 被误滤；LLM 抽取的 user_profile 带具体 project 值，
        仅同 project 查询可见。回填后持久化值与投影列一致，召回（project 列）与复核
        （system_metadata.project）两侧对齐。``project`` 参数由调用方决定：user_profile
        传空串（跨项目可见），其余传具体项目值。
        """
        sm = unit.system_metadata or {}
        if collective_destination_of(sm) or sm.get("project") == project:
            return
        sm = dict(sm)
        sm["project"] = project
        unit.system_metadata = sm

    @staticmethod
    def _scope_of(unit: MemoryUnit) -> tuple[str, str, str, str, str]:
        """取 ``unit.scope`` 五段（org/space/user/agent/session），落 ``memory_unit`` scope 列。

        scope 持久化在 ``unit_json``（``memory_codec`` 写成顶层 list，dumps 不剥除），
        与 coords（TRANSIENT，dumps 剥除）不同——故 scope 无需 read-modify-write 空兜底守卫：
        读回的 unit 必带完整 scope，update 时 scope 不变（``_validate_units`` 保证
        ``unit.scope == 方法入参 scope``）。
        """
        s = unit.scope
        return (s.org, s.space, s.user, s.agent, s.session)

    @staticmethod
    def _has_project_predicate(filters) -> bool:
        """filters 里是否存在 ``system_metadata.project`` 谓词。

        召回兜底用：无 project 谓词时须保留「只召回空串行」语义（跨项目可见记忆），
        不能因走编译路径径而无谓词即放宽成全库召回。存在性判断用 ``iter_clauses``
        平铺（仅判存在、不合并值），逻辑安全。
        """
        fields = {_PROJECT_FILTER_FIELD, "system_metadata.collective.project"}
        return any(clause.field in fields for clause in iter_clauses(filters))

    @staticmethod
    def _category_of(unit: MemoryUnit) -> str:
        """落 memory_class 值，空落 ``long_term_memory``（文档记忆根设计 §2/§5）。

        md.write 已在写入 md 前兜底回填 memory_class（文档记忆根设计 §4 步骤6 关键细节），
        故此处一般非空；留兜底是为防直接调 ``insert_units``（不经 md.write）的场景。
        """
        metadata = unit.system_metadata or {}
        return metadata.get(MEMORY_CLASS_KEY) or _DEFAULT_CLASS

    @staticmethod
    def _md_filename_of(unit: MemoryUnit) -> str:
        """读取 md.write 回填的 ``system_metadata[MD_FILENAME_KEY]`` 相对路径。"""
        return (unit.system_metadata or {}).get(MD_FILENAME_KEY) or ""

    # -- DocumentShadowIndex 契约 ------------------------------------------- #

    @property
    def supports_protected_documents(self) -> bool:
        return True

    def protected_document(self, path: str) -> ProtectedDocument | None:
        with self._lock:
            return self._protected_document(self._ensure_conn(), path)

    @staticmethod
    def _protected_row(conn: sqlite3.Connection, path: str):
        select = "SELECT path, snapshot, unit_ids FROM protected_document"
        row = conn.execute(f"{select} WHERE path=?", (path,)).fetchone()
        if row is not None or os.name != "nt":
            return row
        # A Windows file event can report a different case for the same path.
        row = conn.execute(f"{select} WHERE path=? COLLATE NOCASE", (path,)).fetchone()
        if row is not None or path.isascii():
            return row
        folded = os.path.normcase(path)
        keys = conn.execute("SELECT path FROM protected_document")
        for (key,) in keys:
            if os.path.normcase(key) == folded:
                return conn.execute(f"{select} WHERE path=?", (key,)).fetchone()
        return None

    @classmethod
    def _protected_document(cls, conn: sqlite3.Connection, path: str) -> ProtectedDocument | None:
        row = cls._protected_row(conn, path)
        return ProtectedDocument(row[1], tuple(json.loads(row[2]))) if row else None

    def _indexed_md_aliases(self, conn: sqlite3.Connection) -> dict[str, list[str]]:
        """Windows 对账复用不同路径的原始拼写，避免每查一份日记就重扫全部文件名。"""
        # total_changes 跟踪本连接写入，data_version 跟踪其他连接的提交。
        version = conn.total_changes, conn.execute("PRAGMA data_version").fetchone()[0]
        if version != self._md_alias_version:
            aliases: dict[str, list[str]] = {}
            for (name,) in conn.execute(_INDEXED_MD_NAMES):
                aliases.setdefault(watchdog_path_key(name), []).append(name)
            self._md_aliases = aliases
            self._md_alias_version = version
        return self._md_aliases

    def _md_filename_clause(self, conn: sqlite3.Connection, path: str) -> tuple[str, list[str]]:
        if not path or os.path.normcase("A") == "A":
            return "md_filename = ?", [path]
        names = self._indexed_md_aliases(conn).get(watchdog_path_key(path), [path])
        return f"md_filename IN ({','.join('?' for _ in names)})", names.copy()

    def document_units(self, path: str) -> list[MemoryUnit]:
        with self._lock:
            conn = self._ensure_conn()
            where, params = self._md_filename_clause(conn, path)
            rows = conn.execute(
                f"SELECT unit_json FROM memory_unit WHERE {where} ORDER BY rowid", params,
            ).fetchall()
            return [loads(row[0]) for row in rows]

    def commit_protected_documents(
        self, changes, inserted, superseded, publish, *, deleted=None, ordinary_updates=None,
    ) -> None:
        with self._lock:
            conn = self._ensure_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                for path, (expected, current) in changes.items():
                    row = self._protected_row(conn, path)
                    existing = ProtectedDocument(row[1], tuple(json.loads(row[2]))) if row else None
                    if existing != expected:
                        raise ConflictError("protected document", path)
                    conn.execute(
                        "INSERT INTO protected_document(path, snapshot, unit_ids) VALUES (?, ?, ?) "
                        "ON CONFLICT(path) DO UPDATE SET snapshot=excluded.snapshot, "
                        "unit_ids=excluded.unit_ids",
                        (row[0] if row else path, current.text, json.dumps(current.unit_ids)),
                    )
                for unit in inserted:
                    self._insert_one(conn, unit)
                for unit in superseded:
                    self._update_one(conn, unit)
                for unit in ordinary_updates or ():
                    path = unit.system_metadata[MD_FILENAME_KEY]
                    if self._protected_document(conn, path) is not None:
                        raise ConflictError("ordinary document", path)
                    self._update_one(conn, unit)
                self._delete_rows(conn, [unit.id for unit in (deleted or ())])
                with publish():
                    conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def insert_units(self, scope: Scope, units: list[MemoryUnit]) -> None:
        with self._lock:
            conn = self._ensure_conn()
            # Reserve the writer before the duplicate check reads from a shared index.
            conn.execute("BEGIN IMMEDIATE")
            try:
                for unit in units:
                    self._insert_one(conn, unit)
                conn.execute("COMMIT")
            except Exception as exc:
                conn.execute("ROLLBACK")
                logger.error("shadow insert failed, rolled back: %s", exc)
                raise

    def _insert_one(self, conn: sqlite3.Connection, unit: MemoryUnit) -> None:
        # 冲突预检：unit_id 已存在报 ConflictError（对齐 KVStore.insert 语义，文档记忆根设计 §11.3）
        existing = conn.execute("SELECT 1 FROM memory_unit WHERE unit_id=?", (unit.id,)).fetchone()
        if existing is not None:
            raise ConflictError("shadow", unit.id)

        self._check_embedding_space(conn)
        content = self._content_of(unit)
        content_hash = self._content_hash(content)
        md_filename = self._md_filename_of(unit)
        category = self._category_of(unit)
        project = self._project_of(unit)
        # user_profile 无 project 归属（md 走 USER.md 全局单文件，落 root 顶层），
        # 影子索引 project 列恒落空串——召回按 project IN ('', value) 时空串行跨项目可见。
        # 不强制则带 coords 写入的 user_profile 会落具体 project 值，撤掉 category 分批后
        # 不带 coords 召回（IN ('')）召不回它，全局可见性丢失。
        if category == "user_profile":
            project = _DEFAULT_PROJECT
        self._sync_project_metadata(unit, project)
        lifecycle = _lifecycle_of(unit)
        t_valid = _t_valid_of(unit)
        t_invalid = _t_invalid_of(unit)
        t_event = _t_event_of(unit)
        unit_json = dumps(unit)

        # ① memory_unit（拿隐式 rowid，FTS5/vec0 靠它关联，文档记忆根设计 §11.2 注 A）。
        # scope 五列与 project 同级下推：org/space/user/agent/session 严格等值隔离
        # （对齐 KV 五段等值 WHERE，见 sqlite_kv_store），与 project（收窄维，
        # IN ['', value]）正交。user_profile 的 project 空串守卫（见上方）不延伸到 scope
        # ——scope 是身份隔离维，user_profile 的 scope 必须是真实值。
        conn.execute(
            "INSERT INTO memory_unit "
            "(unit_id, content_hash, md_filename, project, "
            'org, space, "user", agent, session, '
            "category, lifecycle, t_valid, t_invalid, t_event, unit_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                unit.id,
                content_hash,
                md_filename,
                project,
                *self._scope_of(unit),
                category,
                lifecycle,
                t_valid,
                t_invalid,
                t_event,
                unit_json,
            ),
        )
        row = conn.execute("SELECT rowid FROM memory_unit WHERE unit_id=?", (unit.id,)).fetchone()
        rowid = row[0]

        # ② memory_fts：注入 tokenizer 预分词成 token 串，
        # FTS5 tokenize='simple' 不二次分词（文档记忆根设计 §11.5）。
        tokens = self._tokenizer.tokenize(content)
        fts_content = " ".join(tokens)
        conn.execute(
            "INSERT INTO memory_fts (rowid, content) VALUES (?,?)",
            (rowid, fts_content),
        )

        # ③ memory_vec：embedder 向量化 content，vec0 rowid 与 memory_unit 对齐。
        # 降级模式（embedder 为 None 或 vec 未加载）跳过向量写入，只留倒排+全量。
        if self.vec_enabled:
            vec = self._embedder.embed([content])[0]
            conn.execute(
                "INSERT INTO memory_vec (rowid, embedding) VALUES (?,?)",
                (rowid, _vec_to_blob(vec)),
            )

    # -- 查询类：get_units/update_units/delete_units/list_units/list_units_by_md 已全部落地 -- #

    def get_units(
        self, scope: Scope, unit_ids: list[str], *, relax_session: bool = False
    ) -> list[MemoryUnit]:
        """按 ``unit_id`` 点查全量 ``MemoryUnit``（文档记忆根设计 §11.3 / 文档记忆根设计 §5.1）。

        ``scope`` 原生隔离——影子索引靠 scope 保等值 WHERE 隔离（对齐 KV 保等值
        过滤），与 project（收窄维）+ category（落盘键）正交。点查按 scope
        等值过滤（与 ``insert_units`` 一致：写入落 scope 列，读回按 scope 等值）。

        **缺失 id 省略（不抛 NotFoundError）**：与 :class:`~storage.kv.KVStore.get`
        「缺失即报错」是刻意差异——影子索引点查服务召回侧 materialize（§4.2），
        命中的 ``unit_id`` 来自 ``search_fulltext``/``search_vector`` 的 ``ScoredID``,
        若中途被删应静默跳过而非整批失败。返回列表按下标对应**输入顺序**组装
        （与 ``KVStore.mget`` 保序一致），便于调用方按下标对位。

        **检索物化放宽（``relax_session=True``）**：仅检索物化侧使用——与
        ``search_fulltext`` / ``search_vector`` 共用 ``_recall_scope_clause`` 口径
        （默认 ``org``/``space``/``user``/``agent`` 四段严格等值、仅放宽 ``session``；
        仅非空 ``space`` 且 ``KERNEL_COORD_KEYS`` 全空的纯空间 Scope 按硬分区维放宽主体维），
        确保跨 session 或经 PEP 授权的纯空间召回命中的 unit 回读时不被误滤（MissingMemoryUnit）。
        点查/列表等用户态接口保持 ``relax_session=False``（严格 5 维等值）。
        """
        if not unit_ids:
            return []
        scope_where, scope_params = (
            _recall_scope_clause(scope) if relax_session else _scope_clause(scope, SCOPE_DIMS)
        )
        with self._lock:
            conn = self._ensure_conn()
            placeholders = ",".join("?" for _ in unit_ids)
            rows = conn.execute(
                f"SELECT unit_id, unit_json FROM memory_unit "
                f"WHERE unit_id IN ({placeholders}){scope_where}",
                (*unit_ids, *scope_params),
            ).fetchall()
        # 命中 id → MemoryUnit；非 dict/无 id 的 unit_json 经 loads 归 None，过滤掉
        # （memory_codec.loads 对非 MemoryUnit 字节返回 None，见该模块容错演进说明）。
        hits: dict[str, MemoryUnit | None] = {}
        for uid, raw in rows:
            unit = loads(bytes(raw))
            if unit is not None:
                hits[uid] = unit
        # 按输入顺序保序组装，缺失/非法的下标直接省略（不补 None，不抛错）。
        return [hits[uid] for uid in unit_ids if uid in hits]

    def find_unit_ids_by_content_hash(self, scope: Scope, content_hash: str) -> list[str]:
        """按 ``content_hash`` 在 scope 内反查 ``unit_id``（文档记忆根设计 §D3）。

        ``read_md_file`` / ``edit_md_file`` 的 hash 反查落点：读 md 按块算
        ``content_hash``（与 :meth:`_content_hash` 同口径 ``sha256`` 不归一化）后，用
        本方法反查命中的 ``unit_id``，再经 :meth:`get_units` 取完整 ``MemoryUnit``。

        scope 5 段等值隔离——与 :meth:`get_units` 同口径（``org``/``space``/``user``/
        ``agent``/``session`` 五段 AND 等值），**非** :meth:`list_units_by_md` 的跨 scope
        例外口径。read/edit 是用户态接口须严格按 scope 隔离：同一 content_hash 在不同
        scope 下是不同 unit（同文件不同用户写入相同正文行），跨 scope 返回会泄漏。
        看门狗诊断（``list_units_by_md``）才跨 scope，本方法不沿用其例外。

        走已有 ``idx_content_hash`` 索引（建表 DDL 第 154 行），``WHERE content_hash=?
        AND <scope 5 段等值>`` 是索引前缀点查，O(log n)。

        返回顺序：SQLite 默认 rowid 升序（插入顺序），未显式 ``ORDER BY``——调用方
        （``read_md_file``）按 md 块解析顺序逐 hash 反查再 :meth:`get_units` 组装，
        不依赖本方法返回顺序。同 ``content_hash`` 同 scope 下可命中多个 unit（不同
        md 文件写了相同正文行），返回全部命中；空命中返回空列表。
        """
        with self._lock:
            conn = self._ensure_conn()
            rows = conn.execute(
                "SELECT unit_id FROM memory_unit WHERE content_hash=? "
                'AND org=? AND space=? AND "user"=? AND agent=? AND session=?',
                (
                    content_hash,
                    scope.org,
                    scope.space,
                    scope.user,
                    scope.agent,
                    scope.session,
                ),
            ).fetchall()
        return [uid for (uid,) in rows]

    def update_units(self, scope: Scope, units: list[MemoryUnit]) -> None:
        """覆写全量 ``unit_json``，按 ``content_hash`` 变化判定投影是否重建
        （文档记忆根设计 §11.3）。

        id 不存在报 :class:`NotFoundError`（对齐 :meth:`KVStore.update`）。``scope`` 不参与
        过滤（与 insert/get/list 同口径，靠 project+category 隔离）。

        **投影重建规则（§11.3 契约，§5.2.1/§5.2.2 两场景）**：
        - content_hash 变（content 改，如 §5.2.1 OVERWRITE）→ 重建 FTS5 倒排 + vec0 向量
          （jieba 重分词重排 + 重 embed）；
        - content_hash 未变（只改状态字段，如 §5.2.2 SUPERSEDE 旧版设 t_invalid/lifecycle）
          → 只覆写 ``unit_json``，**不重建投影**（content 没变，重排倒排/重 embed 是浪费）。

        算子内部先 SELECT 旧 content_hash 比对，再决定投影是否重建——这天然支持上层
        ``mode=FORWARD_ONLY`` 调用（仅改状态字段时 content_hash 不变，自动走「只覆写
        unit_json」路径，正是 FORWARD_ONLY 期望的「检索索引不动」语义，无需 update_units
        自身感知 mode）。

        重建走「DELETE 旧行 + INSERT 新行」而非 UPDATE 原地改——FTS5/vec0 虚表对原地
        UPDATE 支持不稳（vec0 无 UPDATE 语义，FTS5 原地 UPDATE 会触发整行重索引但行为
        依赖实现版本），显式 DELETE+INSERT 语义清晰、跨版本一致（与 delete_units 同范式，
        §12.7「external content 不级联，必须双写」）。
        """
        with self._lock:
            conn = self._ensure_conn()
            try:
                conn.execute("BEGIN")
                for unit in units:
                    self._update_one(conn, unit)
                conn.execute("COMMIT")
            except Exception as exc:
                conn.execute("ROLLBACK")
                logger.error("shadow update failed, rolled back: %s", exc)
                raise

    def _update_one(self, conn: sqlite3.Connection, unit: MemoryUnit) -> None:
        # 旧行定位：id 不存在报缺失（对齐 KVStore.update 语义，文档记忆根设计 §11.3）。
        # project/md_filename/category 一并取出，供下方「空兜底守卫」保留旧列值。
        row = conn.execute(
            "SELECT rowid, content_hash, project, md_filename, category "
            "FROM memory_unit WHERE unit_id=?",
            (unit.id,),
        ).fetchone()
        if row is None:
            raise NotFoundError("shadow", unit.id)
        rowid, old_hash, old_project, old_md_filename, old_category = row

        content = self._content_of(unit)
        new_hash = self._content_hash(content)
        if new_hash != old_hash:
            self._check_embedding_space(conn)
        md_filename = self._md_filename_of(unit)
        category = self._category_of(unit)
        project = self._project_of(unit)
        # 投影列空兜底守卫：coords 是 TRANSIENT 键（dumps 剥除，memory_codec），
        # 从影子索引读回的 unit 无 coords；system_metadata.project 非 TRANSIENT 可
        # 留存，_project_of 优先读它——agent 场景写入的 unit 读回仍能取到 project。
        # 仅 coords-only 的 unit（router/watchdog）读回落空串兜底。若不守卫，任何
        # read-modify-write 循环（SUPERSEDE 改 lifecycle、dedup UPDATE 合并、
        # LifecycleManager.transition/sweep——unit 都取自读回）都会把原 project="p_xxx"
        # 的行重置为空串，下次按 project 隔离召回即丢失。
        # 取到兜底值时保留旧列值：project 是写入时确定的归属坐标（F07 语义下
        # 不可变），读到兜底只可能是"上游丢了瞬态上下文"而非"调用方想改归属"。
        # md_filename 同理（md.write 回填的内部指针，重建 unit 对象的上游可能
        # 丢键，覆写空串会让 list_units_by_md 的看门狗对账失锚）；category 同理
        # （memory_class 是落盘键、读回保留，取到兜底说明上游重建对象丢了键）。
        # lifecycle/t_valid/t_invalid/t_event 不守卫——它们是 update 的语义本体
        # （SUPERSEDE 改的就是它们），且 t_valid=None 是合法值非兜底。
        destination = collective_destination_of(unit.system_metadata)
        if project == _DEFAULT_PROJECT and old_project and destination in ("", "project"):
            project = old_project
        if not md_filename and old_md_filename:
            md_filename = old_md_filename
        if category == _DEFAULT_CLASS and old_category:
            category = old_category
        # user_profile 无 project 归属，project 列恒落空串（与 insert_units 同口径，
        # 见写入侧守卫）。放 category/project 兜底守卫之后，覆盖其结果——防旧数据
        # user_profile 的 old_project 为具体值或更新入参缺省 memory_class 时被错误保留。
        if category == "user_profile":
            project = _DEFAULT_PROJECT
        self._sync_project_metadata(unit, project)
        # md_filename 回填进 unit.system_metadata：守卫只把旧值兜进投影列局部变量，
        # 不回填会让 dumps(unit) 序列化的 unit_json 丢键 → get_units 读回不带键 →
        # 下一轮 read-modify-write 的 old 也不带键（传染性丢失）。MD_FILENAME_KEY 是
        # 落盘键（不在 TRANSIENT 集合，memory.py），回填让 unit_json 与投影列一致。
        # md_filename 是不可变内部路径（写入时确定，update 改 content/lifecycle 不改
        # 归属），回填是还原非篡改。就地 mutate 入参 unit——与 md.write 回填同款模式
        # （local_markdown_store.py:131）。composite update 与 shadow 同引用、shadow
        # 在 md 调用之前执行，回填后 composite 能从 unit.system_metadata 取到。
        if md_filename:
            sm = unit.system_metadata
            if not sm or sm.get(MD_FILENAME_KEY) != md_filename:
                sm = dict(sm or {})
                sm[MD_FILENAME_KEY] = md_filename
                unit.system_metadata = sm
        lifecycle = _lifecycle_of(unit)
        t_valid = _t_valid_of(unit)
        t_invalid = _t_invalid_of(unit)
        t_event = _t_event_of(unit)
        unit_json = dumps(unit)

        # ① memory_unit 全字段覆写（unit_json + content_hash + md_filename + project
        # + scope 五列 + category + lifecycle/t_valid/t_invalid/t_event 投影列，rowid 不变
        # ——FTS5/vec0 靠 rowid 关联，换 rowid 会断链）。投影列无论 content_hash 是否变都
        # 覆写：SUPERSEDE 旧版只改 lifecycle/t_invalid（content_hash 不变），投影列仍须同步
        # （谓词下推依赖它们）。scope 五列由 _scope_of 取值——update 时 scope 不变
        # （_validate_units 保证 unit.scope == 方法入参 scope），无守卫。
        conn.execute(
            "UPDATE memory_unit "
            "SET content_hash=?, md_filename=?, project=?, "
            'org=?, space=?, "user"=?, agent=?, session=?, '
            "category=?, lifecycle=?, t_valid=?, t_invalid=?, t_event=?, unit_json=? "
            "WHERE unit_id=?",
            (
                new_hash,
                md_filename,
                project,
                *self._scope_of(unit),
                category,
                lifecycle,
                t_valid,
                t_invalid,
                t_event,
                unit_json,
                unit.id,
            ),
        )

        # ② 投影重建仅当 content_hash 变（content 改）。content_hash 未变（只改状态字段）
        # → 跳过投影重建，只覆写 unit_json（上面已 UPDATE），与 §11.3 契约一致。
        if new_hash == old_hash:
            return

        # FTS5 重建：删旧行再插新行（token 串重分词，文档记忆根设计 §11.5）。
        conn.execute("DELETE FROM memory_fts WHERE rowid=?", (rowid,))
        tokens = self._tokenizer.tokenize(content)
        fts_content = " ".join(tokens)
        conn.execute(
            "INSERT INTO memory_fts (rowid, content) VALUES (?,?)",
            (rowid, fts_content),
        )

        self._invalidate_vectors(conn, [rowid])
        if self.vec_enabled:
            vec = self._embedder.embed([content])[0]
            conn.execute(
                "INSERT INTO memory_vec (rowid, embedding) VALUES (?,?)",
                (rowid, _vec_to_blob(vec)),
            )

    def delete_units(self, scope: Scope, unit_ids: list[str]) -> None:
        """按 ``unit_id`` 删全量 + 投影（幂等），同事务显式删三表（文档记忆根设计 §11.3）。

        **幂等**：删不存在的 id 静默跳过（不报 NotFoundError），与 :meth:`KVStore.delete`
        「缺失不报错」对齐——delete 语义是「确保不存在」，非「必须已存在」。

        **同事务显式删三表**（§12.7「external content 不级联，必须双写」）：memory_fts /
        memory_vec 与 memory_unit 靠隐式 rowid 关联、无外键/触发器级联，删 memory_unit 行
        不会自动清理投影行，故必须显式删。顺序：先删投影（fts/vec，靠 rowid），再删主表
        （靠 unit_id）——先查 rowid 再删，两段独立、顺序不影响结果，但先投影后主表语义清晰。

        ``scope`` 不参与过滤——幂等删除按 ``unit_id`` 不限 scope（看门狗删、补偿回滚删
        依赖跨 scope 幂等）。影子索引其余方法已加 scope 原生隔离，本方法是幂等语义例外。

        降级时仍须使旧向量失效，避免 rowid 复用后错误关联新记忆。
        """
        with self._lock:
            conn = self._ensure_conn()
            if not unit_ids:
                return
            try:
                conn.execute("BEGIN")
                self._delete_rows(conn, unit_ids)
                conn.execute("COMMIT")
            except Exception as exc:
                conn.execute("ROLLBACK")
                logger.error("shadow delete failed, rolled back: %s", exc)
                raise

    def _delete_rows(self, conn: sqlite3.Connection, unit_ids: list[str]) -> None:
        # 各批共用调用方事务，避免一次 IN 超过 SQLite 绑定参数上限。
        # pysqlite3 可能未暴露连接限制接口，沿用保守批量。
        batch_size = _SQLITE_IN_BATCH
        if hasattr(conn, "getlimit") and hasattr(sqlite3, "SQLITE_LIMIT_VARIABLE_NUMBER"):
            limit = conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
            batch_size = max(1, min(batch_size, limit))
        for start in range(0, len(unit_ids), batch_size):
            self._delete_batch(conn, unit_ids[start:start + batch_size])

    def _invalidate_vectors(self, conn: sqlite3.Connection, rowids: list[int]) -> None:
        if not self.vec_enabled:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='memory_vec'").fetchone():
                return
        if self._vec_ext_loaded:
            placeholders = ",".join("?" for _ in rowids)
            conn.execute(f"DELETE FROM memory_vec WHERE rowid IN ({placeholders})", rowids)
        else:
            conn.executemany(
                "INSERT OR IGNORE INTO memory_vec_pending_delete(rowid) VALUES (?)",
                ((rowid,) for rowid in rowids),
            )
            logger.warning("sqlite_vec unavailable, deferred deletion of %d vector(s)", len(rowids))

    def _delete_batch(self, conn: sqlite3.Connection, unit_ids: list[str]) -> None:
        placeholders = ",".join("?" for _ in unit_ids)
        # 先查存在的 rowid（幂等：只删存在的 id，缺失静默跳过）。
        rows = conn.execute(
            f"SELECT rowid FROM memory_unit WHERE unit_id IN ({placeholders})",
            tuple(unit_ids),
        ).fetchall()
        rowids = [r[0] for r in rows]
        if rowids:
            rowid_ph = ",".join("?" for _ in rowids)
            conn.execute(
                f"DELETE FROM memory_fts WHERE rowid IN ({rowid_ph})",
                tuple(rowids),
            )
            self._invalidate_vectors(conn, rowids)
            conn.execute(
                f"DELETE FROM memory_unit WHERE unit_id IN ({placeholders})",
                tuple(unit_ids),
            )

    def sync_experience_document(
        self, scope: Scope, path: str, units: dict[str, MemoryUnit],
    ) -> None:
        """Reconcile one document without committing a partial index update."""
        with self._lock:
            conn = self._ensure_conn()
            try:
                conn.execute("BEGIN")
                rows = conn.execute(
                    "SELECT unit_id, unit_json FROM memory_unit WHERE md_filename=?",
                    (path,),
                ).fetchall()
                previous = {uid: loads(raw) for uid, raw in rows}
                if units and any(
                    unit is not None and unit.scope != scope for unit in previous.values()
                ):
                    raise ValidationError("Experience document belongs to a different scope")
                for uid, unit in units.items():
                    if uid not in previous:
                        self._insert_one(conn, unit)
                    elif unit != previous[uid]:
                        self._update_one(conn, unit)
                self._delete_rows(conn, list(previous.keys() - units.keys()))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    supports_profile_inputs = True
    supports_document_consolidation = True

    _PROFILE_INPUT_JSON_FIELDS = (
        "tier",
        "system_metadata.team",
        "system_metadata.group",
        "system_metadata.collective_destination",
        "system_metadata.shareable",
    )
    _PROFILE_UPDATE_TRIGGER = (
        "CREATE TRIGGER IF NOT EXISTS profile_input_update "
        "AFTER UPDATE OF content_hash, lifecycle, t_valid, t_invalid, category, "
        "t_event, md_filename, project, unit_json ON memory_unit "
        "WHEN OLD.content_hash IS NOT NEW.content_hash OR OLD.lifecycle IS NOT NEW.lifecycle "
        "OR OLD.t_valid IS NOT NEW.t_valid OR OLD.t_invalid IS NOT NEW.t_invalid "
        "OR OLD.category IS NOT NEW.category OR OLD.md_filename IS NOT NEW.md_filename "
        "OR OLD.project IS NOT NEW.project OR OLD.t_event IS NOT NEW.t_event "
        + "".join(
            f"OR json_extract(CAST(OLD.unit_json AS TEXT), '$.{field}') IS NOT "
            f"json_extract(CAST(NEW.unit_json AS TEXT), '$.{field}') "
            for field in _PROFILE_INPUT_JSON_FIELDS
        )
        + "BEGIN DELETE FROM profile_input WHERE unit_id=OLD.unit_id; "
        "INSERT INTO profile_input(unit_id) VALUES (NEW.unit_id); END"
    )

    @classmethod
    def _upgrade_profile_update_trigger(cls, conn: sqlite3.Connection) -> None:
        row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='profile_input_update'"
        ).fetchone()
        if row and all(f"'$.{field}'" in row[0] for field in cls._PROFILE_INPUT_JSON_FIELDS):
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DROP TRIGGER IF EXISTS profile_input_update")
            conn.execute(cls._PROFILE_UPDATE_TRIGGER)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise

    @staticmethod
    def _record_profile_time_changes(conn: sqlite3.Connection, *, fresh: bool) -> None:
        # The projections round to milliseconds. Process only completed milliseconds.
        now = int(datetime.now(UTC).timestamp() * 1000) - 1
        conn.execute(
            "CREATE TABLE IF NOT EXISTS profile_time_watermark ("
            "singleton INTEGER PRIMARY KEY CHECK (singleton=1), through_ms INTEGER NOT NULL)"
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_valid ON memory_unit(t_valid)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_memory_invalid ON memory_unit(t_invalid)")
        conn.execute(
            "INSERT OR IGNORE INTO profile_time_watermark(singleton, through_ms) VALUES (1, ?)",
            (now if fresh else 0,),
        )
        (previous,) = conn.execute(
            "SELECT through_ms FROM profile_time_watermark WHERE singleton=1",
        ).fetchone()
        if now <= previous:
            return
        boundaries = (
            "SELECT unit_id FROM memory_unit WHERE t_valid>? AND t_valid<=? AND lifecycle=? "
            "UNION SELECT unit_id FROM memory_unit WHERE t_invalid>? AND t_invalid<=? "
            "AND lifecycle=?"
        )
        conn.execute(
            f"INSERT OR REPLACE INTO profile_input(unit_id) {boundaries}",
            (previous, now, _DEFAULT_LIFECYCLE, previous, now, _DEFAULT_LIFECYCLE),
        )
        conn.execute(
            "UPDATE profile_time_watermark SET through_ms=? WHERE singleton=1", (now,),
        )

    def profile_input_high_watermark(
        self, scope: Scope, *, access: StorageAccessContext | None = None,
    ) -> int:
        """Initialize the commit-ordered profile input index on first use."""
        with self._lock:
            conn = self._ensure_conn()
            conn.execute("BEGIN IMMEDIATE")
            try:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='profile_input'"
                ).fetchone()
                if not exists:
                    conn.execute(
                        "CREATE TABLE profile_input (sequence INTEGER PRIMARY KEY AUTOINCREMENT, "
                        "unit_id TEXT NOT NULL UNIQUE)"
                    )
                    conn.execute(
                        "INSERT INTO profile_input(unit_id) SELECT unit_id FROM memory_unit "
                        "ORDER BY rowid"
                    )
                    conn.execute(
                        "CREATE TRIGGER profile_input_insert AFTER INSERT ON memory_unit BEGIN "
                        "INSERT INTO profile_input(unit_id) VALUES (NEW.unit_id); END"
                    )
                    conn.execute(
                        "CREATE TRIGGER profile_input_delete AFTER DELETE ON memory_unit BEGIN "
                        "DELETE FROM profile_input WHERE unit_id=OLD.unit_id; END"
                    )
                    conn.execute(self._PROFILE_UPDATE_TRIGGER)
                self._record_profile_time_changes(conn, fresh=not exists)
                row = conn.execute(
                    "SELECT seq FROM sqlite_sequence WHERE name='profile_input'"
                ).fetchone()
                conn.commit()
                return int(row[0]) if row else 0
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def _ensure_consolidation_members(conn: sqlite3.Connection) -> None:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS memory_consolidation_target "
            "(target TEXT PRIMARY KEY, revision INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS memory_consolidation_member ("
            "target TEXT NOT NULL, unit_id TEXT NOT NULL, cluster_id TEXT NOT NULL, "
            "partition_key TEXT NOT NULL, content_hash TEXT NOT NULL, vector TEXT NOT NULL, "
            "PRIMARY KEY(target, unit_id))"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_consolidation_member_partition "
            "ON memory_consolidation_member(target, partition_key)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_consolidation_member_unit "
            "ON memory_consolidation_member(unit_id)"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS consolidation_member_delete "
            "AFTER DELETE ON memory_unit BEGIN "
            "DELETE FROM memory_consolidation_member WHERE unit_id=OLD.unit_id; END"
        )
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS consolidation_member_move "
            "AFTER UPDATE OF md_filename ON memory_unit "
            "WHEN OLD.md_filename IS NOT NEW.md_filename BEGIN "
            "DELETE FROM memory_consolidation_member WHERE unit_id=OLD.unit_id; END"
        )

    def summary_headers(
        self, scope: Scope, key: str, *, access: StorageAccessContext | None = None,
    ) -> dict[str, str]:
        with self._lock:
            row = self._ensure_conn().execute(
                "SELECT headers_json FROM long_term_summary_header WHERE document_key=?", (key,),
            ).fetchone()
        return json.loads(row[0]) if row else {}

    def save_summary_headers(
        self, scope: Scope, key: str, headers: dict[str, str], *,
        access: StorageAccessContext | None = None,
    ) -> None:
        with self._lock:
            self._ensure_conn().execute(
                "INSERT INTO long_term_summary_header VALUES (?, ?) "
                "ON CONFLICT(document_key) DO UPDATE SET headers_json=excluded.headers_json",
                (key, json.dumps(headers)),
            )

    def consolidation_vectors(
        self, scope: Scope, texts: list[str], *, access: StorageAccessContext | None = None,
    ) -> list[list[float]]:
        embedder = self._embedder or HashingEmbedder(self._tokenizer, dim=256)
        return embedder.embed(texts)

    def consolidation_members(
        self, scope: Scope, buckets: list[Scope], key: str, *,
        partitions: list[str] | None = None,
        access: StorageAccessContext | None = None,
    ) -> list[ConsolidationMember]:
        if not buckets or partitions == []:
            return []
        coordinates = json.dumps([
            (bucket.org, bucket.space, bucket.user, bucket.agent, bucket.session)
            for bucket in buckets
        ])
        now = int(datetime.now(UTC).timestamp() * 1000)
        limits = []
        params = [key, _DEFAULT_LIFECYCLE, now, now]
        if partitions is not None:
            limits.append("AND c.partition_key IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(partitions))
        selection = " ".join(limits)
        params.append(coordinates)
        with self._lock:
            conn = self._ensure_conn()
            self._ensure_consolidation_members(conn)
            rows = conn.execute(
                f"""SELECT c.cluster_id, m.unit_id, m.org, m.space, m.user, m.agent, m.session,
                           c.partition_key, c.content_hash, c.vector
                    FROM memory_consolidation_member AS c
                    JOIN memory_unit AS m ON m.unit_id=c.unit_id AND m.content_hash=c.content_hash
                    WHERE c.target=? AND m.lifecycle=?
                        AND (m.t_valid IS NULL OR m.t_valid<=?)
                        AND (m.t_invalid IS NULL OR m.t_invalid>?)
                        {selection}
                        AND EXISTS (
                            SELECT 1 FROM json_each(?) AS bucket
                            WHERE m.org=json_extract(bucket.value,'$[0]')
                                AND m.space=json_extract(bucket.value,'$[1]')
                                AND m.user=json_extract(bucket.value,'$[2]')
                                AND m.agent=json_extract(bucket.value,'$[3]')
                                AND m.session=json_extract(bucket.value,'$[4]')
                        )
                    ORDER BY c.cluster_id, m.unit_id""",
                params,
            ).fetchall()
        return [
            ConsolidationMember(
                cluster, uid, Scope(org=org, space=space, user=user, agent=agent, session=session),
                partition, digest, json.loads(vector),
            )
            for cluster, uid, org, space, user, agent, session, partition, digest, vector in rows
        ]

    def consolidation_guard(
        self, scope: Scope, key: str, *, access: StorageAccessContext | None = None,
    ) -> AbstractContextManager:
        path = self._resolved_db_path()
        suffix = hashlib.sha256(key.encode()).hexdigest()
        if path == ":memory:":
            return document_operation(
                f"consolidation:{id(self)}:{suffix}", f"consolidation-memory:{id(self)}:{suffix}",
            )
        lock_path = Path(f"{Path(path).resolve()}.{suffix}.consolidation")
        return open_exclusive_writer_file(lock_path, "Memory consolidation")

    def consolidation_cluster_revision(
        self, scope: Scope, key: str, *, access: StorageAccessContext | None = None,
    ) -> int:
        with self._lock:
            conn = self._ensure_conn()
            self._ensure_consolidation_members(conn)
            return self._consolidation_cluster_revision(conn, key)

    @staticmethod
    def _consolidation_cluster_revision(conn: sqlite3.Connection, key: str) -> int:
        row = conn.execute(
            "SELECT revision FROM memory_consolidation_target WHERE target=?", (key,),
        ).fetchone()
        return row[0] if row else 0

    def save_consolidation_members(
        self, scope: Scope, key: str, members: list[ConsolidationMember], *, revision: int,
        access: StorageAccessContext | None = None,
    ) -> None:
        with self._lock:
            conn = self._ensure_conn()
            self._ensure_consolidation_members(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                if self._consolidation_cluster_revision(conn, key) != revision:
                    raise ConflictError("consolidation target", key)
                for member in members:
                    self._save_consolidation_member(conn, key, member)
                conn.execute(
                    "INSERT INTO memory_consolidation_target VALUES (?, ?) "
                    "ON CONFLICT(target) DO UPDATE SET revision=excluded.revision",
                    (key, revision + 1),
                )
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def _save_consolidation_member(
        conn: sqlite3.Connection, key: str, member: ConsolidationMember,
    ) -> None:
        bucket = member.scope
        current = conn.execute(
            'SELECT lifecycle FROM memory_unit WHERE unit_id=? AND content_hash=? '
            'AND org=? AND space=? AND "user"=? AND agent=? AND session=?',
            (member.unit_id, member.content_hash,
             bucket.org, bucket.space, bucket.user, bucket.agent, bucket.session),
        ).fetchone()
        if current is None:
            return
        if not member.cluster_id or current[0] != _DEFAULT_LIFECYCLE:
            conn.execute(
                "DELETE FROM memory_consolidation_member WHERE target=? AND unit_id=?",
                (key, member.unit_id),
            )
            return
        conn.execute(
            "INSERT INTO memory_consolidation_member VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(target, unit_id) DO UPDATE SET cluster_id=excluded.cluster_id, "
            "partition_key=excluded.partition_key, content_hash=excluded.content_hash, "
            "vector=excluded.vector",
            (key, member.unit_id, member.cluster_id, member.partition, member.content_hash,
             json.dumps(member.vector, allow_nan=False)),
        )

    def consolidation_cursor(
        self, scope: Scope, key: str, *, through: int | None = None,
        access: StorageAccessContext | None = None,
    ) -> int:
        with self._lock:
            conn = self._ensure_conn()
            conn.execute(
                "CREATE TABLE IF NOT EXISTS memory_consolidation_cursor ("
                "key TEXT PRIMARY KEY, sequence INTEGER NOT NULL)"
            )
            if through is not None:
                conn.execute(
                    "INSERT INTO memory_consolidation_cursor(key, sequence) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET sequence=max(sequence, excluded.sequence)",
                    (key, through),
                )
                return through
            row = conn.execute(
                "SELECT sequence FROM memory_consolidation_cursor WHERE key=?", (key,),
            ).fetchone()
            return int(row[0]) if row else 0

    def profile_input_page(
        self, scope: Scope, after: int, through: int, limit: int, *,
        document: str | None = None, access: StorageAccessContext | None = None,
    ) -> list[tuple[int, str, bytes]]:
        document_filter = ""
        params = [scope.org, scope.space, scope.user, scope.agent, scope.session, after, through]
        if document is not None:
            diary = f"{PurePosixPath(document).parent / 'daily_memory'}/"
            document_filter = (
                "AND (m.md_filename IN (?, ?) "
                "OR substr(replace(m.md_filename, char(92), '/'), 1, ?) = ?) "
            )
            params.extend([document, document.replace("/", "\\"), len(diary), diary])
        params.append(limit)
        with self._lock:
            rows = self._ensure_conn().execute(
                "SELECT p.sequence, m.unit_id, m.unit_json FROM profile_input AS p "
                "JOIN memory_unit AS m ON m.unit_id=p.unit_id "
                'WHERE m.org=? AND m.space=? AND m."user"=? AND m.agent=? AND m.session=? '
                "AND p.sequence>? AND p.sequence<=? "
                f"{document_filter}ORDER BY p.sequence LIMIT ?",
                params,
            ).fetchall()
        return [(seq, uid, bytes(raw)) for seq, uid, raw in rows]

    def profile_input_owner_scopes(
        self, scope: Scope, after: int, through: int, *, access: StorageAccessContext | None = None,
    ) -> list[Scope]:
        with self._lock:
            rows = self._ensure_conn().execute(
                "SELECT DISTINCT m.agent, m.session FROM profile_input AS p "
                "JOIN memory_unit AS m ON m.unit_id=p.unit_id "
                'WHERE m.org=? AND m.space=? AND m."user"=? '
                "AND p.sequence>? AND p.sequence<=? ORDER BY m.agent, m.session",
                (scope.org, scope.space, scope.user, after, through),
            ).fetchall()
        return [
            Scope(org=scope.org, space=scope.space, user=scope.user, agent=agent, session=session)
            for agent, session in rows
        ]

    def list_units(self, scope: Scope) -> list[tuple[str, bytes]]:
        """全量拉 ``(unit_id, unit_json bytes)``，供 list 接口内存过滤排序分页（F07 §5.3）。

        与 :meth:`get_units` 同口径：``scope`` 原生隔离——影子索引靠 scope 五段等值 WHERE
        隔离（对齐 KV），与 project+category 正交。**过滤/排序/分页不在此做**，交上层
        ``CompositeStorage.list`` 文档分流后复用
        :func:`kv_impl.memory_list.list_memory_entries`（与 KV ``scan→list_memory_entries``
        同构：拉该 scope raw → 内存过滤 memory_types/filters → 按 t_ingest 稳定排序 → 分页）。

        返回 ``list[tuple[str, bytes]]``，与 ``KVMemoryListResult.entries`` 同构——
        上层无需区分来源（KV scan 还是 shadow list_units），统一喂进
        ``list_memory_entries`` 即可。

        排序：此处仅按 ``unit_id`` 升序返回（稳定但不语义化），**最终排序由上层
        ``list_memory_entries._sort_key`` 按 ``t_ingest`` 稳定排序覆盖**（见该模块）——
        与 KV ``scan`` 不保证顺序、由上层排序的范式一致。此处不强加语义排序，避免
        与上层二次排序冲突、也避免大表场景下 SQL ORDER BY 的额外排序开销。

        ``unit_json`` 非法行（loads 归 None）不在此过滤——上层 ``list_memory_entries``
        已对 ``loads(raw) is None`` 跳过（见该模块 ``for key, raw in entries`` 循环），
        与 KV 路径容错一致。
        """
        with self._lock:
            conn = self._ensure_conn()
            rows = conn.execute(
                "SELECT unit_id, unit_json FROM memory_unit "
                'WHERE org=? AND space=? AND "user"=? AND agent=? AND session=? '
                "ORDER BY unit_id",
                (scope.org, scope.space, scope.user, scope.agent, scope.session),
            ).fetchall()
        return [(uid, bytes(raw)) for uid, raw in rows]

    def list_units_by_md(
        self, scope: Scope, md_filename: str, *, lifecycle: str | None = None
    ) -> list[tuple[str, str]]:
        """按 ``md_filename`` 查该文件所有 unit，供看门狗同步用（文档记忆根设计 §12.3）。

        返回 ``(unit_id, content_hash)`` 二元组。看门狗比 md 文件现存 unit 与 shadow
        索引登记的 content_hash 判定漂移（文档记忆根设计 §12.3），故只需 ``content_hash`` 不需
        ``unit_json`` 全量。``scope`` 不参与过滤——看门狗跨 scope 诊断（用空 Scope() 占位，
        加 scope WHERE 会断对账）。md 文件按 memory_class+coords.project 组织、不按 scope
        组织，单文件可含多 scope unit。影子索引其余方法已加 scope 原生隔离，本方法是看门狗诊断例外。

        ``lifecycle`` 可选过滤：非 None 时拼 ``AND lifecycle = ?``——看门狗 delete 侧对账
        只取 active 行（``LifecycleState.ACTIVE.value``），排除 superseded/archived/forgotten
        历史行（SUPERSEDE 后 md 已删旧块、shadow 保留旧行，md 无此 hash 是正确终态而
        非删除信号，不应进入 to_delete 对账）。insert 侧「已知块」扣除用 None 的全集
        （旧文件可能仍有已归档或遗忘的块，须命中历史行避免重插 active，见
        ``LocalWatchdog._sync_one``）。None 不过滤（跨 scope 诊断原行为）。

        Windows 合并同一文件的全部路径拼写，区分大小写的平台直接按原始路径等值查询。
        """
        with self._lock:
            conn = self._ensure_conn()
            where, params = self._md_filename_clause(conn, md_filename)
            if lifecycle is not None:
                where += " AND lifecycle = ?"
                params.append(lifecycle)
            rows = conn.execute(
                f"SELECT unit_id, content_hash FROM memory_unit WHERE {where}", params,
            ).fetchall()
        return [(uid, ch) for uid, ch in rows]

    def list_published_blocks(self, scope: Scope, md_filename: str) -> list[tuple[str, str]]:
        with self._lock:
            conn = self._ensure_conn()
            where, params = self._md_filename_clause(conn, md_filename)
            rows = conn.execute(
                f"SELECT unit_id, content_hash FROM memory_unit WHERE {where} "
                "AND (lifecycle='active' OR (lifecycle='archived' AND "
                "json_type(CAST(unit_json AS TEXT), ?) IS NOT 'true'))",
                [*params, f"$.system_metadata.{MD_BLOCK_RETIRED_KEY}"],
            ).fetchall()
        return [(uid, ch) for uid, ch in rows]

    def list_md_filenames(self, scope: Scope) -> list[str]:
        """Include unowned-only files so downtime deletions also clear their hashes.

        Cross-scope like ``list_units_by_md``: the md layout groups files by
        memory_class/project, not by scope, so a single file can hold units from
        several scopes and the reconcile list must not be narrowed by scope.
        """
        with self._lock:
            conn = self._ensure_conn()
            unowned = "SELECT DISTINCT md_filename FROM watchdog_unowned_block"
            if os.path.normcase("A") == "A":
                return [name for (name,) in conn.execute(f"{_INDEXED_MD_NAMES} UNION {unowned}")]
            names = {key: paths[0] for key, paths in self._indexed_md_aliases(conn).items()}
            for (name,) in conn.execute(unowned):
                names.setdefault(watchdog_path_key(name), name)
        return list(names.values())

    supports_unowned_blocks = True

    def pending_watchdog_paths(self) -> set[str]:
        with self._lock:
            rows = self._ensure_conn().execute("SELECT path FROM watchdog_pending_reconcile")
            return {path for (path,) in rows}

    def set_pending_watchdog_paths(self, paths: set[str]) -> None:
        with self._lock, self._ensure_conn() as conn:
            conn.execute("BEGIN")
            conn.execute("DELETE FROM watchdog_pending_reconcile")
            conn.executemany(
                "INSERT INTO watchdog_pending_reconcile(path) VALUES (?)",
                ((path,) for path in paths),
            )

    def unowned_hashes_by_md(self, scope: Scope, md_filename: str) -> set[str]:
        with self._lock:
            rows = self._ensure_conn().execute(
                "SELECT content_hash FROM watchdog_unowned_block WHERE md_filename=?",
                (watchdog_path_key(md_filename),),
            )
            return {digest for (digest,) in rows}

    def update_unowned_hashes_by_md(
        self, scope: Scope, md_filename: str, *, add: set[str], remove: set[str],
    ) -> None:
        if not add and not remove:
            return
        path = watchdog_path_key(md_filename)
        with self._lock, self._ensure_conn() as conn:
            conn.execute("BEGIN")
            conn.executemany(
                "DELETE FROM watchdog_unowned_block WHERE md_filename=? AND content_hash=?",
                ((path, digest) for digest in remove),
            )
            conn.executemany(_INSERT_UNOWNED, ((path, digest) for digest in add))

    def quarantine_empty_watchdog_units(self) -> int:
        """在文档资源锁内迁移旧看门狗生成的无主记录，不修改 Markdown。"""
        with self._lock:
            conn = self._ensure_conn()
            rows = conn.execute(
                "SELECT unit_id, md_filename, content_hash, unit_json FROM memory_unit "
                "WHERE org='' AND space='' AND \"user\"='' AND agent='' AND session='' "
                "AND lifecycle='active' AND md_filename<>'' AND content_hash<>''"
            )
            pending: dict[str, tuple[str, str]] = {}
            for uid, name, digest, raw in rows:
                path = watchdog_path_key(name)
                if not _ordinary_watchdog_path(path):
                    continue
                # 旧表补列时默认空串，必须以序列化条目复核实际归属和来源。
                try:
                    unit = loads(raw)
                except (ValueError, TypeError, AttributeError, OverflowError):
                    unit = None
                if unit is None:
                    logger.warning("Watchdog quarantine skipped an undecodable record in %s", path)
                    continue
                if unit.scope != Scope() or unit.provenance != ["watchdog_sync"]:
                    continue
                if unit.system_metadata.get("memory_type") in ("experience", "skill"):
                    continue
                if self._protected_document(conn, path) is None:
                    pending[uid] = (path, digest)
            if not pending:
                return 0
            with conn:
                conn.execute("BEGIN")
                conn.executemany(_INSERT_UNOWNED, pending.values())
                self._delete_rows(conn, list(pending))
            return len(pending)

    def latest_scope_by_md(self, scope: Scope, md_filename: str) -> Scope | None:
        """按文件查最近插入且 org 非空的 Scope，无有效历史返 None。

        供看门狗建新 unit 时继承 scope（md 文件不编码 org/space/user/agent/session，按同文件
        最新归属近似）。不限 scope WHERE（看门狗跨 scope 取该文件最新归属，与
        ``list_units_by_md`` 同例外——加 scope WHERE 会过滤掉非空 scope 的历史 unit）。

        排序口径 ``rowid DESC``：SQLite 隐式 rowid 单调递增 = 最后插入。``t_ingest`` 不在
        memory_unit 表上（在 ``unit_json`` 内，无法 ORDER BY）；``t_event``/``t_invalid``
        哨兵化无区分度；``t_valid`` 允许 NULL 且可被上游回填非 now 值。rowid 是唯一可靠口径。
        """
        with self._lock:
            conn = self._ensure_conn()
            where, params = self._md_filename_clause(conn, md_filename)
            row = conn.execute(
                'SELECT org, space, "user", agent, session FROM memory_unit '
                f"WHERE {where} AND org <> '' ORDER BY rowid DESC LIMIT 1",
                params,
            ).fetchone()
        if row is None:
            return None
        org, space, user, agent, session = row
        return Scope(org=org, space=space, user=user, agent=agent, session=session)

    def latest_project_by_md(self, scope: Scope, md_filename: str) -> str:
        with self._lock:
            conn = self._ensure_conn()
            where, params = self._md_filename_clause(conn, md_filename)
            scope_where, scope_params = _scope_clause(scope, SCOPE_DIMS)
            row = conn.execute(
                f"SELECT project FROM memory_unit WHERE {where}{scope_where} "
                "ORDER BY rowid DESC LIMIT 1",
                (*params, *scope_params),
            ).fetchone()
        return row[0] if row else ""

    def scopes(
        self, *, memory_type: str | None = None, exclude_memory_type: bool = False,
    ) -> list[Scope]:
        """枚举 memory_unit 表已有 Scope（对齐 ``sqlite_kv_store.scopes`` 范式）。

        供文档模式 lifecycle/space sweep（如 ``cloud_engine.purge_space``）枚举 scope。
        ``SELECT DISTINCT org, space, "user", agent, session`` 返回 list[Scope]。
        """
        sql = 'SELECT DISTINCT org, space, "user", agent, session FROM memory_unit'
        args = ()
        if memory_type is not None:
            op = "!=" if exclude_memory_type else "="
            sql += f" WHERE {_MEMORY_TYPE_SQL} {op} ?"
            args = (memory_type,)
        with self._lock:
            conn = self._ensure_conn()
            rows = conn.execute(sql, args).fetchall()
        return [
            Scope(
                org=org_name,
                space=space_name,
                user=user_name,
                agent=agent_name,
                session=session_name,
            )
            for org_name, space_name, user_name, agent_name, session_name in rows
        ]

    # -- 召回（单批按 project 过滤，路径甲：不再按 category 分批）----------- #

    def search_fulltext(
        self, scope: Scope, query: TextQuery, *, strict_scope: bool = False
    ) -> list[ScoredID]:
        """FTS5 倒排召回，BM25 排序。project 谓词经 ``_compile_system_filters`` 编译下推
        （保留 AND/OR 语义，替代已移除的旧平铺集合）。

        project 谓词取自 ``query.filters`` 里的 ``system_metadata.project``（上层 coords
        折算下推）：单条 ``IN ["", value]`` 编译成 ``project IN ('', value)``——一条 SQL
        同时搜当前 project + 默认 project（跨项目可见的空串行 + 本项目行），与旧路径等价。
        多条 project 谓词（系统收窄 AND 用户过滤）按 AND/OR 逻辑编译，不再降级成 OR 并集。
        无 project 谓词（未带 coords）→ 兜底 ``project = ''``，只召回跨项目可见的空串行
        （保留旧平铺路径无谓词返 ``[""]`` 的语义，避免放宽成全库召回）。
        category 维度不在召回 SQL 过滤——若需按类别收窄，上层应通过 query.filters 显式传
        category 谓词。

        query.text 先用注入 tokenizer 预分词成 token 串再 MATCH，与写入侧 insert_units
        口径一致（文档记忆根设计 §11.5）。FTS5 是前置过滤，无召回不足风险（§4.4.2）。
        """
        with self._lock:
            conn = self._ensure_conn()
            tokens = self._tokenizer.tokenize(query.text)
            # OR 连接：FTS5 空格分隔是隐式 AND——查询分词中任一词不在文档里
            # （如「张三喜欢什么咖啡」里的「什么」）整条 0 命中。自然语言查询
            # 常带疑问词/停用词，AND 语义让召回普遍落空。改 OR 后任一词命中即
            # 进入候选，多词同命中的文档靠 bm25 名次靠前；代价是单高频词查询
            # 可能召回一批弱相关，由 top_k 截断与上层 RRF 名次合并消化。
            #
            # 净化与转义：结巴分词会把 JSON/标点切成单字符 token——{ } : " 等
            # 都是 FTS5 语法字符（列限定、字符串引号），裸拼进 MATCH 会触发
            # "fts5: syntax error near OR"。先丢弃不含字母数字汉字的纯标点 token
            # （这类 token 对召回无贡献），剩余 token 每个用 FTS5 双引号短语包裹，
            # 双引号字符本身在短语内双写转义。
            match_expr = " OR ".join(_build_fts5_phrase(t) for t in tokens if _has_word_char(t))
            if not match_expr:
                return []
            # 系统前置谓词（unit_id/lifecycle/t_valid/t_invalid/t_event/project）统一编译下推：
            # project 走编译路径保留 AND/OR（见 _SYSTEM_PREDICATE_COLUMNS 注释）。
            sys_sql, sys_params = _compile_system_filters(query.filters)
            # 无 project 谓词兜底：保留「只召回空串行」语义，避免无谓词即全库召回。
            if not self._has_project_predicate(query.filters):
                proj_default = "project = ?"
                proj_default_params: list = [_DEFAULT_PROJECT]
                sys_sql = f"({sys_sql}) AND {proj_default}" if sys_sql else proj_default
                sys_params = [*sys_params, *proj_default_params]
            sys_where = f" AND ({sys_sql})" if sys_sql else ""
            # scope 原生隔离：默认仅在非空 space 纯空间 Scope 时按硬分区维放宽主体维，
            # 其余情形维持四段严格等值（仅放宽 session）；strict_scope=True 时严格五段等值。
            scope_where, scope_params = _recall_scope_clause(scope, strict_scope=strict_scope)
            k = query.top_k

            params = (match_expr, *sys_params, *scope_params, k)
            rows = _fetch_search_rows(
                conn,
                f"SELECT m.unit_id, bm25(memory_fts) AS score "
                f"FROM memory_fts JOIN memory_unit m ON m.rowid = memory_fts.rowid "
                f"WHERE memory_fts MATCH ? "
                f"{sys_where}{scope_where} "
                f"ORDER BY score LIMIT ?",
                params,
            )
        # 按 score 升序取 top_k（bm25 是负值，越小越相关 → 升序后最相关在前，取前 k 个）
        merged = list(rows)
        merged.sort(key=lambda r: r[1])
        return [ScoredID(id=r[0], score=r[1]) for r in merged[:k]]

    def search_vector(
        self, scope: Scope, query: VectorQuery, *, strict_scope: bool = False
    ) -> list[ScoredID]:
        """sqlite-vec KNN 向量召回。project 谓词经 ``_compile_system_filters`` 编译下推
        （保留 AND/OR 语义，与 search_fulltext 同口径）。

        vec0 是 post-filter（§4.4.3）：先按距离取 top-k 近邻，再 JOIN WHERE 过滤。
        project 隔离度高时召回不足，用过采样兜底（``k * _oversample`` 取近邻，过滤后
        按 distance 排序截断到目标 k）。无 project 谓词兜底 ``project = ''``（只召回
        跨项目可见空串行，与 search_fulltext 同口径）。

        显式 ID、memory_class、is_credential 或 team 约束通常先筛选满足系统条件及 Scope
        的候选，再计算 L2 距离排序截断；避免高分无关记录挤占候选。
        单独或 AND 中的 memory_class != team_memory 与 is_credential != true 不触发此路径；
        若无其他 ID/类别/凭据/团队约束，则复用 KNN 过采样后 SQL 过滤，不足时不补取。
        OR/NOT 中的类别、凭据或团队约束保留原路径。先筛选路径的距离计算量取决于
        过滤后的候选数，top_k 只限制返回数量。

        **降级模式**（``vec_enabled=False``）：返回空列表，不抛错——让上层检索编排照常运行，
        只是向量召回缺一路（倒排召回仍可用）。
        """
        with self._lock:
            conn = self._ensure_conn()
            if not self.vec_enabled:
                return []
            # 系统前置谓词（unit_id/lifecycle/t_valid/t_invalid/t_event/project）统一编译下推
            # （与 search_fulltext 同口径，见 _compile_system_filters）。
            sys_sql, sys_params = _compile_system_filters(query.filters)
            # 无 project 谓词兜底：保留「只召回空串行」语义。
            if not self._has_project_predicate(query.filters):
                proj_default = "project = ?"
                proj_default_params: list = [_DEFAULT_PROJECT]
                sys_sql = f"({sys_sql}) AND {proj_default}" if sys_sql else proj_default
                sys_params = [*sys_params, *proj_default_params]
            sys_where = f" AND ({sys_sql})" if sys_sql else ""
            # scope 原生隔离：与 search_fulltext 共用 _recall_scope_clause 口径。
            scope_where, scope_params = _recall_scope_clause(scope, strict_scope=strict_scope)
            k = query.top_k
            qblob = _vec_to_blob(query.vector)

            prefilter = strict_scope or _requires_vector_prefilter(query.filters)
            if (
                not strict_scope
                and prefilter
                and not _requires_vector_prefilter(
                    query.filters, ignore_default_visibility=True
                )
            ):
                # Leave the visibility predicate in both SQL plans. The partial index
                # makes the scope probe cheap when no restricted document can crowd out KNN.
                prefilter = conn.execute(
                    f"SELECT 1 FROM memory_unit WHERE {_COLLECTIVE_SHAREABLE_SQL} = 0"
                    f"{scope_where} LIMIT 1",
                    scope_params,
                ).fetchone() is not None
            where_sql = f"{sys_where}{scope_where}"
            where_params = (*sys_params, *scope_params)
            if self._embedding_space:
                where_sql += " AND EXISTS (SELECT 1 FROM memory_vec_space WHERE id=1 AND space=?)"
                where_params = (*where_params, self._embedding_space)
            if prefilter:
                # Score exact distances after filtering memory_unit. CROSS JOIN keeps
                # memory_unit as the outer scan and does not require SQLite 3.35's CTE hint.
                rows = _fetch_search_rows(
                    conn,
                    f"SELECT m.unit_id, vec_distance_l2(v.embedding, ?) AS score "
                    f"FROM memory_unit m CROSS JOIN memory_vec v ON v.rowid = m.rowid "
                    f"WHERE 1=1 {where_sql} ORDER BY score LIMIT ?",
                    (qblob, *where_params, k),
                )
            else:
                # 过采样兜底（post-filter 召回不足风险，§4.4.3）：普通召回保持 vec0 KNN
                # 预算契约（不回落全表预过滤，对齐 knn-does-not-refill）；strict_scope=True
                # 走上方预过滤确保去重严格隔离。
                oversample = k * _DEFAULT_OVERSAMPLE
                rows = _fetch_search_rows(
                    conn,
                    f"SELECT m.unit_id, v.distance AS score "
                    f"FROM memory_vec v JOIN memory_unit m ON m.rowid = v.rowid "
                    f"WHERE v.embedding MATCH ? AND k = ? "
                    f"{where_sql} "
                    f"ORDER BY v.distance LIMIT ?",
                    (qblob, oversample, *where_params, k),
                )
        merged = list(rows)
        # distance 越小越相关；升序取 top_k
        merged.sort(key=lambda r: r[1])
        # vec0 distance 是距离（越小越相关），转 ScoredID 时取负让"越大越相关"口径统一
        return [ScoredID(id=r[0], score=-r[1]) for r in merged[:k]]


def _fetch_search_rows(conn: sqlite3.Connection, sql: str, params: tuple) -> list[tuple]:
    """Use SQLite's effective parameter limit regardless of the Python driver."""
    try:
        return conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError as exc:
        if str(exc) == "too many SQL variables":
            raise ValidationError("document search exceeds the SQLite parameter limit") from exc
        raise


def _vec_to_blob(vec: list[float]) -> bytes:
    """float 向量 → sqlite-vec 期望的小端 float32 连续字节。"""
    import struct

    return struct.pack(f"<{len(vec)}f", *vec)


# -- 注册到 ShadowIndexProducer（实现自注册，新增无需改 producer/build_kernel） -- #

logger = get_logger(__name__)


def _has_indexed_vectors(path: Path) -> bool:
    """Read-only startup check, before opening an index with a different embedder."""
    if not path.exists():
        return False
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vec'"
        ).fetchone()
        if not table:
            return False
        try:
            extension = _try_import_sqlite_vec()
            if extension is None:
                return True
            db.enable_load_extension(True)
            extension.load(db)
            db.enable_load_extension(False)
            return db.execute("SELECT 1 FROM memory_vec LIMIT 1").fetchone() is not None
        except (AttributeError, OSError, sqlite3.Error, RuntimeError):
            # An unreadable vector table must never be treated as empty.
            return True


def _shadow_settings(config):
    from jiuwen_memory.common.security.privacy.base import privacy_enabled
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    # 跨 namespace 读 markdown_store.default 的 root，供 db_path 派生（F07 §6.6）。
    # markdown store 的 root 在它自己的 namespace params 里（不在 shadow 的 params），
    # 须经 ctx.lookup 跨 namespace 取。未配 markdown_store 时 root 为 None → db_path 回退兜底。
    markdown_root = None
    try:
        md_spec = config.ctx.lookup("markdown_store", "default")
        markdown_root = (md_spec.params or {}).get("root")
    except Exception as e:
        # 未配 markdown_store 是正常状态（走 db_path 兜底），但配置损坏也会走到这里，
        # 打 debug 日志让回退可观测，避免静默行为偏移无迹可查。
        logger.debug(
            "get markdown_store.default failed, shadow sqlite db_path use default path, "
            "exception msg: %s",
            e,
        )
    db_path = Factory.cfg_get(config, "db_path", None)
    config_source = ConfigSourceProducer.get_cached("default", ctx=config.ctx)
    if privacy_enabled(config):
        config_source = None
        if db_path and db_path != ":memory:":
            db_path = os.path.abspath(db_path)
        if markdown_root:
            markdown_root = os.path.abspath(markdown_root)
    return db_path, markdown_root, config_source


def _shadow_db_exists(path: Path) -> bool | None:
    try:
        path.stat()
        return True
    except FileNotFoundError:
        # Windows 在父路径为普通文件时也报路径不存在。用 lstat 避免跳过悬空链接。
        for entry in (path, *path.parents):
            try:
                entry.lstat()
            except FileNotFoundError:
                continue
            return False if entry != path and entry.is_dir() else None
        return None


def _vector_index_probe(config):
    db_path, root, source = _shadow_settings(config)
    path = Path(resolve_shadow_db_path(source, db_path, root))

    def probe():
        try:
            exists = _shadow_db_exists(path)
            if exists is not True:
                return exists
            uri = path.resolve().as_uri() + "?mode=ro"
            # Wait briefly for a concurrent commit, but never stall control-plane polling.
            with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
                return db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_vec'"
                ).fetchone() is not None
        except (sqlite3.Error, OSError, ValueError):
            return None

    return probe


@ShadowIndexProducer.register(
    "sqlite",
    config_inspectors={
        "document_probe": lambda config: _has_indexed_vectors,
        "vector_index_probe": _vector_index_probe,
        "at_rest_locations": lambda config: {
            "db_path": AtRestLocation(
                config.get("db_path"), requires_declaration=config.get("db_path") != ":memory:"
            )
        }
    },
)
def _build(config):
    db_path, markdown_root, config_source = _shadow_settings(config)
    # embedder 可选（降级）：config 显式配了 embedder 才注入，否则传 None → 降级模式。
    # 不用 dep(default=...) 是因为 default=None 会抛 ValidationError（dep 无 default 报错），
    # 这里要的是"未配就 None"而非"未配就报错"。
    embedder = None
    if "embedder" in config.params:
        embedder = EmbedderProducer.dep(config)
    return SqliteDocumentShadowIndex(
        db_path,
        embedder=embedder,
        embedding_space=config.params.get("embedding_space"),
        legacy_hashing_space=config.params.get("legacy_hashing_space"),
        tokenizer=TokenizerProducer.dep(config, default="jieba"),
        config_source=config_source,
        markdown_root=markdown_root,
    )
