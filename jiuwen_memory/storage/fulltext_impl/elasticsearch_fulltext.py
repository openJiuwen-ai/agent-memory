# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ElasticsearchFulltextStore — 基于 Elasticsearch 的全文倒排实现。

实现 :class:`~storage.fulltext.FulltextStore`：``insert/update/delete/get`` 走文档
CRUD，``search`` 走 ``match`` 关键词检索（BM25）。``scope`` 为方法显式入参——写入
时落到文档的 ``scope`` 嵌套字段，``search`` / 按 id 的 ``get`` / ``delete`` 物理
约束在该 scope 内（对非空维度施加 ``term`` 过滤），实现原生隔离（§5.2 / §7）；
``id`` 是 scope 内逻辑主键，物理 ``_id`` 由 scope+id 生成，``filters`` 仅承载 scope 之外的谓词。

工厂在装配期预加载 ``elasticsearch``，连接和建索引仍惰性执行；
未安装/未就绪不影响 ``import storage``。
客户端经 ``_es_client.build_es_client`` 按 api 风格构造：``8`` 走 elasticsearch-py
8.x 官方客户端（既有路径）；``7`` 走 ``Es7Client`` 适配层（elasticsearch-py 7.x，
服务 7.10.x 存量集群，见 F11）。风格由 builder 装配期 ``api_style`` 解析并校验。
"""

from __future__ import annotations

import hashlib
from typing import Any

from jiuwen_memory.common.errors import (
    BackendError,
    ConflictError,
    HealthCheckError,
    NotFoundError,
    ValidationError,
)
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.trace import TraceLevel, trace_event
from jiuwen_memory.common.type_def import (
    FilterClause,
    FilterExpr,
    FilterLogic,
    FilterOp,
    Scope,
    filter_field_metadata_key,
)
from jiuwen_memory.common.type_def.memory_filter import normalize_is_credential_clause_value
from jiuwen_memory.storage.fulltext import FulltextProducer

from .._es_client import build_es_client, resolve_api_style, verify_client_major_version
from .._support import (
    SCOPE_NAMESPACE_VERSION,
    preload_backend,
    read_ssl_config,
    require_tls_scheme,
    scope_dims,
    scope_namespace,
    scope_namespace_logical_id,
    wrap_backend,
)
from ..base import StoreType
from ..capability import StoreCapability
from ..fulltext import FulltextStore
from ..types import Document, ScoredHit, ScoredID, TextQuery
from .retrieval_stopwords import RETRIEVAL_STOPWORDS

logger = get_logger(__name__)

_RANGE_OPS = {FilterOp.GT: "gt", FilterOp.GTE: "gte", FilterOp.LT: "lt", FilterOp.LTE: "lte"}
_METADATA_ARRAY_FIELDS = "metadata_array_fields"

#: ES 对物理 ``_id`` 的硬上限（UTF-8 字节）。超长物理 ID 写入会被拒绝，重建索引不会放宽。
_ES_DOC_ID_MAX_BYTES = 512
_ES_DOC_ID_HASH_PREFIX = f"{SCOPE_NAMESPACE_VERSION}h:"


#: ``record_ids_for_units`` 的分页大小与上限（不超过 ES 默认 max_result_window）。
_RECORD_LOOKUP_PAGE = 500
_RECORD_LOOKUP_WINDOW = 10_000


class ElasticsearchFulltextStore(FulltextStore):
    def __init__(
        self,
        *,
        hosts: list[str] | str | None = None,
        index: str = "agent_memory_fulltext",
        username: str | None = None,
        password: str | None = None,
        api_key: str | None = None,
        text_field: str = "text",
        text_analyzer: str | None = None,
        refresh: str = "false",
        api_style: str = "8",
        config_source=None,
        config_namespace: str = "fulltext_store",
        **options: Any,
    ) -> None:
        self._fallback_hosts = hosts or "http://localhost:9200"
        self._config_source = config_source
        self._config_namespace = config_namespace
        self._index = index
        self._text_field = text_field
        # 建索引期分析器，按记忆主语言选（查询侧自动同规则）：
        # 英文 "english"（词干化+去停用词）；中文 "ik_max_word"（需 analysis-ik
        # 插件）或内置 "cjk"（二元切分兜底）；中英混合优先 ik_max_word。
        # None = ES standard（英文不词干化、中文单字切分）。仅在索引创建时
        # 生效——已存在的索引不会被重映射，变更后需删除或换 index 重建才能应用。
        self._text_analyzer = text_analyzer
        self._refresh = refresh  # "false" / "true" / "wait_for"
        # 客户端 api 风格（F11）：装配期由 builder 解析后传入（"7"/"8"），直连
        # 构造默认 "8"；ConfigSource 晚绑定重建 client 时沿用已定风格，不重探测。
        self._api_style = api_style
        self._auth = {"username": username, "password": password, "api_key": api_key}
        self._options = options
        self._client: Any = None
        self._client_hosts: object | None = None

    @property
    def client(self) -> Any:
        hosts = self._resolved_hosts()
        fingerprint: object = tuple(hosts) if isinstance(hosts, list) else hosts
        if self._client is not None and self._client_hosts == fingerprint:
            return self._client
        with wrap_backend("elasticsearch connect"):
            self._client = build_es_client(
                hosts,
                style=self._api_style,
                auth=self._auth,
                options=self._options,
                backend="elasticsearch fulltext",
            )
            self._client_hosts = fingerprint
            self._ensure_index()
        return self._client

    # --------------------------------------------------------------- 序列化
    @staticmethod
    def _scope_dict(scope: Scope) -> dict[str, str]:
        return {
            "org": scope.org,
            "space": scope.space,
            "user": scope.user,
            "agent": scope.agent,
            "session": scope.session,
        }

    @staticmethod
    def _doc_id(scope: Scope, logical_id: str) -> str:
        """生成不超过 512 字节的物理 ``_id``；超长时改存全量 SHA-256 摘要。

        scope 与逻辑 ID 的原始长度组合原本就可达 ES 上限，新编码再加 ``v2/:`` 前缀与
        转义膨胀就会越界。摘要由完整原始 ID 计算，稳定且保持跨 scope 隔离；逻辑 ID 仍
        由文档 ``_source.logical_id`` 给出，读取路径不得依赖从摘要反解。
        """
        raw = f"{scope_namespace(scope)}:{logical_id}"
        encoded = raw.encode("utf-8", "surrogatepass")
        if len(encoded) <= _ES_DOC_ID_MAX_BYTES:
            return raw
        return f"{_ES_DOC_ID_HASH_PREFIX}{hashlib.sha256(encoded).hexdigest()}"

    @staticmethod
    def _logical_id(doc_id: str) -> str:
        return scope_namespace_logical_id(doc_id)

    @staticmethod
    def _array_marker(key: str) -> dict[str, Any]:
        return {"term": {_METADATA_ARRAY_FIELDS: key}}

    @classmethod
    def _scalar_match(cls, key: str, query: dict[str, Any]) -> dict[str, Any]:
        return {
            "bool": {
                "filter": [query],
                "must_not": [cls._array_marker(key)],
            }
        }

    @classmethod
    def _filter_clause(cls, fc: FilterClause) -> dict[str, Any]:
        key = filter_field_metadata_key(fc.field)
        value = normalize_is_credential_clause_value(key, fc.op, fc.value)
        field = f"metadata.{key}"
        if fc.op == FilterOp.EQ:
            return cls._scalar_match(key, {"term": {field: value}})
        if fc.op == FilterOp.NE:
            return {"bool": {"must_not": [cls._scalar_match(key, {"term": {field: value}})]}}
        if fc.op == FilterOp.IN:
            return cls._scalar_match(key, {"terms": {field: value}})
        if fc.op == FilterOp.NOT_IN:
            return {"bool": {"must_not": [cls._scalar_match(key, {"terms": {field: value}})]}}
        if fc.op == FilterOp.CONTAINS:
            return {
                "bool": {
                    "filter": [
                        {"term": {field: value}},
                        cls._array_marker(key),
                    ]
                }
            }
        if fc.op in _RANGE_OPS:
            # Lucene 的 range 对多值字段是「任一成员命中即匹配」，会让数组字段被范围
            # 谓词选中；真源复核与 pg 编译器都判否（pg 用 jsonb_typeof='number' 守卫）。
            # 此处同样限定标量，避免同一谓词在不同后端给出不同候选集。
            return cls._scalar_match(key, {"range": {field: {_RANGE_OPS[fc.op]: value}}})
        raise ValidationError(f"unsupported filter op for fulltext: {fc.op}")

    @classmethod
    def _compile_filter(cls, expr: FilterExpr | None) -> dict[str, Any] | None:
        """把完整 FilterExpr 编译为 Elasticsearch bool/filter Query DSL。"""
        if expr is None:
            return None
        if isinstance(expr, FilterClause):
            return cls._filter_clause(expr)
        children = [cls._compile_filter(child) for child in expr.children]
        compiled = [child for child in children if child is not None]
        if expr.logic is FilterLogic.AND:
            return {"bool": {"filter": compiled}}
        if expr.logic is FilterLogic.OR:
            return {"bool": {"should": compiled, "minimum_should_match": 1}}
        if expr.logic is FilterLogic.NOT:
            return {"bool": {"must_not": compiled}}
        raise ValidationError(f"unsupported filter logic for fulltext: {expr.logic}")

    # --------------------------------------------------------------- CRUD
    def capabilities(self) -> frozenset[StoreCapability]:
        return frozenset(
            {
                StoreCapability.RESOURCE_DESCRIPTOR,
                StoreCapability.SHARD_PREFILTER,
                StoreCapability.UNIT_RECORD_LOOKUP,
            }
        )

    def record_ids_for_units(
        self, scope: Scope, unit_ids: list[str]
    ) -> dict[str, list[str]]:
        """按 ``metadata.unit_id`` 找出该记忆的全部记录 id（F09 D16）。

        依赖 ``metadata.unit_id`` 的 keyword 映射（F09 D16 运维前置条件）。

        ES 是近实时的：刚写入、尚未 refresh 的文档对 search 不可见。搬迁随后会清理
        源分片，漏查即丢记录，所以查询前先显式 refresh 本索引，并分页取全，
        不能只取一页。
        """
        if not unit_ids:
            return {}
        query = {
            "bool": {
                "filter": [
                    *self._scope_filters(scope),
                    {"terms": {"metadata.unit_id": list(unit_ids)}},
                ]
            }
        }
        out: dict[str, list[str]] = {}
        page = _RECORD_LOOKUP_PAGE
        offset = 0
        with wrap_backend(f"elasticsearch record lookup {len(unit_ids)} units"):
            self.client.indices.refresh(index=self._index)
            while True:
                if offset + page > _RECORD_LOOKUP_WINDOW:
                    raise BackendError(
                        f"record lookup for {len(unit_ids)} unit(s) exceeds "
                        f"{_RECORD_LOOKUP_WINDOW} documents; split the request"
                    )
                resp = self.client.search(
                    index=self._index,
                    query=query,
                    from_=offset,
                    size=page,
                    sort=["_doc"],
                    source=["metadata.unit_id", "logical_id"],
                )
                hits = resp.get("hits", {}).get("hits", [])
                for hit in hits:
                    src = hit.get("_source") or {}
                    metadata = src.get("metadata") or {}
                    unit_id = metadata.get("unit_id")
                    if isinstance(unit_id, str):
                        logical_id = src.get("logical_id") or self._logical_id(hit["_id"])
                        out.setdefault(unit_id, []).append(logical_id)
                if len(hits) < page:
                    return out
                offset += page

    def resource_descriptor(self) -> str:
        from .._support import sanitize_resource_ids

        hosts = self._resolved_hosts()
        values = [hosts] if isinstance(hosts, str) else list(hosts)
        return f"{sanitize_resource_ids(values)}/{self._index}"

    def store_type(self) -> StoreType:
        return StoreType.FULLTEXT

    def health(self) -> None:
        try:
            ok = self.client.ping()
        except Exception as exc:
            raise HealthCheckError(f"elasticsearch ping failed: {exc}") from exc
        if not ok:
            raise HealthCheckError("elasticsearch ping returned falsy")

    def insert(self, scope: Scope, docs: list[Document]) -> None:
        if not docs:
            return
        ops: list[dict[str, Any]] = []
        for doc in docs:
            ops.append({"create": {"_index": self._index, "_id": self._doc_id(scope, doc.id)}})
            ops.append(self._source(scope, doc))
        with wrap_backend("elasticsearch insert"):
            resp = self.client.bulk(operations=ops, refresh=self._refresh)
        if resp.get("errors"):
            for item in resp["items"]:
                res = item.get("create", {})
                status = res.get("status", 0)
                if status == 409:
                    raise ConflictError(entity="document", key=res.get("_id", ""))
                if status >= 400:
                    raise BackendError(f"elasticsearch insert failed: {res.get('error')}")

    def update(self, scope: Scope, docs: list[Document]) -> None:
        if not docs:
            return
        missing = self._missing_ids(scope, [doc.id for doc in docs])
        if missing:
            raise NotFoundError(entity="document", key=missing[0])
        ops: list[dict[str, Any]] = []
        for doc in docs:
            ops.append({"index": {"_index": self._index, "_id": self._doc_id(scope, doc.id)}})
            ops.append(self._source(scope, doc))
        with wrap_backend("elasticsearch update"):
            resp = self.client.bulk(operations=ops, refresh=self._refresh)
        if resp.get("errors"):
            raise BackendError(f"elasticsearch update failed: {resp['items']}")

    def delete(self, scope: Scope, ids: list[str]) -> None:
        if not ids:
            return
        # 按 _id 精确 bulk delete：物理 _id 由 _doc_id 编码五段 scope，与 insert 的
        # create op 用同一定位方式，隔离由 id 编码保证，无需查询期 scope 过滤。
        # 关键是可见性对齐：bulk delete 走实时路径（版本映射/translog），能看到尚未
        # refresh 的文档；此前用 delete_by_query（搜索类 API）只能删已 refresh 的
        # 文档，与 bulk create 组合时"写入后 ~1s 内删后重建"会静默删 0 条并 409，
        # remove 后未 refresh 文档还会延迟"复活"。
        # 文档不存在时 bulk delete 返回 not_found 且不置 errors——幂等契约保持。
        ops: list[dict[str, Any]] = [
            {"delete": {"_index": self._index, "_id": self._doc_id(scope, doc_id)}}
            for doc_id in ids
        ]
        with wrap_backend("elasticsearch delete"):
            resp = self.client.bulk(operations=ops, refresh=self._refresh)
        if resp.get("errors"):
            for item in resp["items"]:
                res = item.get("delete", {})
                if res.get("status", 0) >= 400:
                    raise BackendError(f"elasticsearch delete failed: {res.get('error')}")

    def get(self, scope: Scope, ids: list[str]) -> list[Document]:
        if not ids:
            return []
        with wrap_backend("elasticsearch get"):
            resp = self.client.mget(
                index=self._index,
                ids=[self._doc_id(scope, doc_id) for doc_id in ids],
            )
        wanted = dict(scope_dims(scope))
        out: list[Document] = []
        for d in resp["docs"]:
            if not d.get("found"):
                continue
            src = d["_source"]
            stored = src.get("scope") or {}
            if all(stored.get(dim) == val for dim, val in wanted.items()):  # scope 内才返回
                out.append(self._to_document(d["_id"], src))
        return out

    def _execute_search(
        self,
        scope: Scope,
        query: TextQuery,
        *,
        source: list[str],
        op_name: str,
    ) -> list[dict[str, Any]]:
        tokens = self._analyze_query(query.text)
        if not tokens:
            return []
        filters = self._scope_filters(scope)
        compiled = self._compile_filter(query.filters)
        if compiled is not None:
            filters.append(compiled)
        keyword_query = {
            "bool": {
                "should": [{"term": {self._text_field: token}} for token in tokens],
                "minimum_should_match": 1,
            }
        }
        bool_query = {"must": [keyword_query], "filter": filters}
        trace_event(
            type(self).__name__,
            "recall_syntax",
            lambda: {
                "query": {"bool": bool_query},
                "size": query.top_k,
                "index": self._index,
            },
            level=TraceLevel.DEBUG,
        )
        with wrap_backend(op_name):
            resp = self.client.search(
                index=self._index,
                query={"bool": bool_query},
                size=query.top_k,
                source=source,
            )
        return resp["hits"]["hits"]

    def search(self, scope: Scope, query: TextQuery) -> list[ScoredID]:
        hits = self._execute_search(
            scope,
            query,
            source=["logical_id"],
            op_name="elasticsearch search",
        )
        results: list[ScoredID] = []
        for hit in hits:
            src = hit.get("_source") or {}
            logical_id = src.get("logical_id") or self._logical_id(hit["_id"])
            results.append(
                ScoredID(
                    id=logical_id,
                    score=float(hit["_score"]),
                )
            )
        return results

    def recall(
        self,
        scope: Scope,
        query: TextQuery,
        output_fields: list[str] | None = None,
    ) -> list[ScoredHit]:
        fields = list(output_fields or ())
        fetch_meta = "metadata" in fields
        unknown = [field for field in fields if field != "metadata"]
        if unknown:
            logger.info(
                "ElasticsearchFulltextStore.recall: output_fields only supports "
                "'metadata', ignoring %s",
                unknown,
            )
        source_fields = ["logical_id", "metadata"] if fetch_meta else ["logical_id"]
        hits = self._execute_search(
            scope,
            query,
            source=source_fields,
            op_name="elasticsearch recall",
        )
        results: list[ScoredHit] = []
        for hit in hits:
            src = hit.get("_source") or {}
            logical_id = src.get("logical_id") or self._logical_id(hit["_id"])
            results.append(
                ScoredHit(
                    id=logical_id,
                    score=float(hit["_score"]),
                    metadata=self._extract_metadata(src) if fetch_meta else {},
                )
            )
        return results

    def _resolved_hosts(self) -> list[str] | str:
        """当前 ES hosts（ConfigSource ``fulltext_store.hosts``）。"""
        from jiuwen_memory.config.binding import resolve_connection_url

        live = resolve_connection_url(
            self._config_source,
            namespace=self._config_namespace,
            field="hosts",
            fallback=(
                self._fallback_hosts
                if isinstance(self._fallback_hosts, str)
                else ",".join(self._fallback_hosts)
            ),
        )
        if live is None:
            return self._fallback_hosts
        # 投影多为逗号分隔串；单 host 保持 str，多 host 拆成 list 供 ES 客户端
        parts = [p.strip() for p in str(live).split(",") if p.strip()]
        if len(parts) <= 1:
            return parts[0] if parts else self._fallback_hosts
        return parts

    def _ensure_index(self) -> None:
        if self._client.indices.exists(index=self._index):
            self._put_array_marker_mapping()
            return

        try:
            self._client.indices.create(
                index=self._index,
                mappings={
                    # 元数据里的字符串一律映射为 keyword：等值/集合/包含过滤需要精确
                    # 匹配（text 的分析器会拆词、小写化，导致 "Red Hat" 之类匹配不上）。
                    #
                    # 整数与浮点数一律映射为 double。metadata 值是 JSON 原生标量，
                    # mapping 由该字段第一条文档决定：不接管 long 的话，先写 8 会把
                    # priority 定成 long，此后 9.5 在索引里被截断成 9——_source 仍显示
                    # 9.5，range gte 9.5 却查不出这条文档。接管 double 则是因为 ES 对
                    # JSON 浮点默认推断 float(32 位，尾数 24 bit)，2^24 以上的整数会
                    # 塌陷——16777216 与 16777217 索引成同一个值，两个 EQ 互相命中。
                    # 布尔仍按动态推断。
                    "dynamic_templates": [
                        {
                            "metadata_dates_as_keyword": {
                                "path_match": "metadata.*",
                                "match_mapping_type": "date",
                                "mapping": {"type": "keyword"},
                            }
                        },
                        {
                            "metadata_strings_as_keyword": {
                                "path_match": "metadata.*",
                                "match_mapping_type": "string",
                                "mapping": {"type": "keyword"},
                            }
                        },
                        {
                            "metadata_longs_as_double": {
                                "path_match": "metadata.*",
                                "match_mapping_type": "long",
                                "mapping": {"type": "double"},
                            }
                        },
                        {
                            "metadata_floats_as_double": {
                                "path_match": "metadata.*",
                                "match_mapping_type": "double",
                                "mapping": {"type": "double"},
                            }
                        },
                    ],
                    "properties": {
                        self._text_field: (
                            {"type": "text", "analyzer": self._text_analyzer}
                            if self._text_analyzer
                            else {"type": "text"}
                        ),
                        "logical_id": {"type": "keyword"},
                        "scope_version": {"type": "keyword"},
                        "scope": {
                            "properties": {
                                "org": {"type": "keyword"},
                                "space": {"type": "keyword"},
                                "user": {"type": "keyword"},
                                "agent": {"type": "keyword"},
                                "session": {"type": "keyword"},
                            }
                        },
                        "metadata": {"type": "object"},
                        # ES 的倒排字段不区分单值与数组。记录数组 key，供 EQ 与
                        # CONTAINS 编译器恢复公共过滤契约里的形态语义；该字段不暴露
                        # 给 Document。
                        _METADATA_ARRAY_FIELDS: {"type": "keyword"},
                    },
                },
            )
        except Exception as exc:
            if "resource_already_exists_exception" not in str(exc):
                raise
            # exists() 与 create() 之间被并发请求抢先创建，按已存在索引处理。
            self._put_array_marker_mapping()

    def _put_array_marker_mapping(self) -> None:
        # mapping 可原地增加，但历史文档没有派生标记，仍需重建索引后才能获得
        # 严格的 EQ / CONTAINS 语义。
        self._client.indices.put_mapping(
            index=self._index,
            properties={
                _METADATA_ARRAY_FIELDS: {"type": "keyword"},
                "scope_version": {"type": "keyword"},
            },
        )

    def _source(self, scope: Scope, doc: Document) -> dict[str, Any]:
        metadata: dict[str, Any] = {}
        for key, value in doc.metadata.items():
            namespace, separator, nested_key = key.partition(".")
            if separator and namespace in {"system_metadata", "user_metadata"}:
                metadata.setdefault(namespace, {})[nested_key] = value
            else:
                metadata[key] = value
        return {
            "logical_id": doc.id,
            self._text_field: doc.text,
            "scope_version": SCOPE_NAMESPACE_VERSION,
            "scope": self._scope_dict(scope),
            "metadata": metadata,
            _METADATA_ARRAY_FIELDS: [
                key for key, value in doc.metadata.items() if isinstance(value, list)
            ],
        }

    @staticmethod
    def _extract_metadata(src: dict[str, Any]) -> dict[str, Any]:
        metadata: dict[str, Any] = {}
        raw = src.get("metadata")
        if not isinstance(raw, dict):
            return metadata
        for key, value in raw.items():
            if key in {"system_metadata", "user_metadata"} and isinstance(value, dict):
                metadata.update(
                    {
                        f"{key}.{nested_key}": nested_value
                        for nested_key, nested_value in value.items()
                    }
                )
            else:
                metadata[key] = value
        return metadata

    def _to_document(self, doc_id: str, src: dict[str, Any]) -> Document:
        return Document(
            id=src.get("logical_id") or self._logical_id(doc_id),
            text=src.get(self._text_field, ""),
            metadata=self._extract_metadata(src),
        )

    def _scope_filters(self, scope: Scope) -> list[dict[str, Any]]:
        """scope 过滤 + 编码版本。

        旧索引里的文档没有 ``scope_version``，只按 ``scope.*`` 过滤会让它们继续被搜索命中，
        但点读/删除按新物理 ``_id`` 定位、永远碰不到它们——搜得到却读不到、删不掉。
        版本字段让所有查询路径与物理 ``_id`` 使用同一版本策略：旧文档一律不命中。
        """
        filters = [{"term": {f"scope.{dim}": val}} for dim, val in scope_dims(scope)]
        filters.append({"term": {"scope_version": SCOPE_NAMESPACE_VERSION}})
        return filters

    def _missing_ids(self, scope: Scope, ids: list[str]) -> list[str]:
        physical_to_logical = {self._doc_id(scope, doc_id): doc_id for doc_id in ids}
        with wrap_backend("elasticsearch mget"):
            resp = self.client.mget(
                index=self._index,
                ids=list(physical_to_logical),
                source=False,
            )
        return [physical_to_logical[d["_id"]] for d in resp["docs"] if not d.get("found")]

    def _analyze_query(self, text: str) -> list[str]:
        """用索引字段的实际 analyzer 分词，并过滤内部中文停用词。"""
        with wrap_backend("elasticsearch analyze query"):
            response = self.client.indices.analyze(
                index=self._index,
                field=self._text_field,
                text=text,
            )
        tokens = (str(item.get("token", "")).strip() for item in response.get("tokens", []))
        return list(
            dict.fromkeys(token for token in tokens if token and token not in RETRIEVAL_STOPWORDS)
        )


# -- 注册到 FulltextProducer（实现自注册，新增无需改 producer/build_kernel） -------- #


@FulltextProducer.register(
    "elasticsearch",
    config_inspectors={"at_rest_locations": lambda config: {"hosts": config.get("hosts")}},
)
def _build(config):
    # 三方库后端：hosts 必填，未配置即在 build 阶段报错；其余构造参数有默认值，可经 params 覆盖。
    from jiuwen_memory.config.config_source import ConfigSourceProducer

    hosts = Factory.require_param(config, "hosts", backend="elasticsearch fulltext")
    ssl = read_ssl_config(config, backend="elasticsearch fulltext")
    options: dict[str, Any] = {}
    if ssl.verify:
        # hosts 只承载地址：elasticsearch-py 解析 URL 时不读 query，证书只能走构造参数。
        require_tls_scheme(
            hosts,
            expected="https",
            component="elasticsearch fulltext",
            param="params.hosts",
        )
        options["ca_certs"] = ssl.ca_cert
    # F11：api_style 解析（显式直通 / auto 探测服务端大版本）+ 已装客户端版本
    # 校验，装配期 fail-fast，不静默降级。探测请求携带已配置凭据，供启用
    # x-pack 安全的集群通过探测（见 F11 D3）。
    probe_auth = (
        (Factory.cfg_get(config, "username"), Factory.cfg_get(config, "password"))
        if Factory.cfg_get(config, "username")
        else (Factory.cfg_get(config, "api_key") or None)
    )
    style = resolve_api_style(
        Factory.cfg_get(config, "api_style"),
        hosts=hosts,
        ssl=ssl,
        auth=probe_auth,
        backend="elasticsearch fulltext",
    )
    verify_client_major_version(style, backend="elasticsearch fulltext")
    store = ElasticsearchFulltextStore(
        hosts=hosts,
        index=Factory.cfg_get(config, "index", "agent_memory_fulltext"),
        username=Factory.cfg_get(config, "username"),
        password=Factory.cfg_get(config, "password"),
        api_key=Factory.cfg_get(config, "api_key"),
        text_field=Factory.cfg_get(config, "text_field", "text"),
        text_analyzer=Factory.cfg_get(config, "text_analyzer"),
        refresh=Factory.cfg_get(config, "refresh", "false"),
        api_style=style,
        config_source=ConfigSourceProducer.get_cached("default"),
        **options,
    )
    preload_backend("elasticsearch")
    return store
