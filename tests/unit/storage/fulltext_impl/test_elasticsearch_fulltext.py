"""Elasticsearch fulltext store 的索引 mapping 单测试。"""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.type_def import ParsedQuery, RecallChannel, Scope
from jiuwen_memory.storage.domain_store_impl.keyword_recaller import KeywordRecaller
from jiuwen_memory.storage.fulltext_impl.elasticsearch_fulltext import ElasticsearchFulltextStore
from jiuwen_memory.storage.store_manager_impl.composite_store_manager import CompositeStoreManager
from jiuwen_memory.storage.types import Document, ScoredHit, ScoredID, TextQuery

pytestmark = pytest.mark.unit


class _FakeIndices:
    def __init__(self, *, exists: bool = False) -> None:
        self._exists = exists
        self.create_error: Exception | None = None
        self.created: dict | None = None
        self.updated: dict | None = None
        self.analyzed: dict | None = None
        self.refreshed: str | None = None
        self.analyze_tokens: list[str] = []

    def exists(self, *, index: str) -> bool:
        return self._exists

    def create(self, **kwargs) -> None:
        if self.create_error is not None:
            raise self.create_error
        self.created = kwargs

    def put_mapping(self, **kwargs) -> None:
        self.updated = kwargs

    def refresh(self, *, index: str) -> None:
        self.refreshed = index

    def analyze(self, **kwargs) -> dict:
        self.analyzed = kwargs
        return {"tokens": [{"token": token} for token in self.analyze_tokens]}


class _FakeClient:
    def __init__(self, *, index_exists: bool = False) -> None:
        self.indices = _FakeIndices(exists=index_exists)
        self.documents: dict[str, dict] = {}
        self.searches: list[dict] = []
        self.search_hits: list[dict] = []
        self.mget_calls: list[dict] = []
        self.bulk_calls: list[dict] = []
        self.delete_by_queries: list[dict] = []
        self.bulk_failures: list[dict] = []  # 每个 bulk item 强制返回的错误项

    def bulk(self, *, operations: list[dict], refresh: str) -> dict:
        self.bulk_calls.append({"operations": operations, "refresh": refresh})
        items: list[dict] = []
        offset = 0
        while offset < len(operations):
            action = operations[offset]
            if "create" in action:
                self.documents[action["create"]["_id"]] = operations[offset + 1]
                items.append({"create": {"_id": action["create"]["_id"], "status": 201}})
                offset += 2
            elif "index" in action:
                self.documents[action["index"]["_id"]] = operations[offset + 1]
                items.append({"index": {"_id": action["index"]["_id"], "status": 200}})
                offset += 2
            else:
                doc_id = action["delete"]["_id"]
                found = doc_id in self.documents
                self.documents.pop(doc_id, None)
                items.append(
                    {"delete": {"_id": doc_id, "status": 200 if found else 404}}
                )
                offset += 1
        if self.bulk_failures:
            items.extend(self.bulk_failures.pop(0))
            return {"errors": True, "items": items}
        return {"errors": False, "items": items}

    def delete_by_query(self, **kwargs) -> dict:
        self.delete_by_queries.append(kwargs)
        return {"took": 0, "total": 0, "deleted": 0}

    def mget(self, *, index: str, ids: list[str], source: object = None) -> dict:
        self.mget_calls.append({"index": index, "ids": ids, "source": source})
        docs: list[dict] = []
        for doc_id in ids:
            if doc_id not in self.documents:
                docs.append({"_id": doc_id, "found": False})
                continue
            item: dict = {"_id": doc_id, "found": True}
            if source is not False:
                item["_source"] = self.documents[doc_id]
            docs.append(item)
        return {"docs": docs}

    def search(self, **kwargs) -> dict:
        self.searches.append(kwargs)
        source_filter = kwargs.get("source")
        hits: list[dict] = []
        for hit in self.search_hits:
            projected = dict(hit)
            raw_source = hit.get("_source")
            if isinstance(source_filter, list) and isinstance(raw_source, dict):
                kept: dict = {}
                for key in source_filter:
                    if key in raw_source:
                        kept[key] = raw_source[key]
                        continue
                    head, _, child = key.partition(".")
                    nested = raw_source.get(head)
                    if child and isinstance(nested, dict) and child in nested:
                        kept.setdefault(head, {})[child] = nested[child]
                projected["_source"] = kept
            elif source_filter is False:
                projected.pop("_source", None)
            hits.append(projected)
        return {"hits": {"hits": hits}}


def test_text_analyzer_is_written_to_index_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient()

    def create_client(*_args: object, **_kwargs: object) -> _FakeClient:
        return client

    elasticsearch = ModuleType("elasticsearch")
    elasticsearch.Elasticsearch = create_client
    monkeypatch.setitem(sys.modules, "elasticsearch", elasticsearch)

    store = ElasticsearchFulltextStore(index="memory_l0", text_analyzer="english")
    assert store.client is client

    assert client.indices.created is not None
    text_mapping = client.indices.created["mappings"]["properties"]["text"]
    assert text_mapping == {"type": "text", "analyzer": "english"}
    metadata_mapping = client.indices.created["mappings"]["properties"]["metadata"]
    assert metadata_mapping == {"type": "object"}
    date_template = client.indices.created["mappings"]["dynamic_templates"][0]
    assert date_template == {
        "metadata_dates_as_keyword": {
            "path_match": "metadata.*",
            "match_mapping_type": "date",
            "mapping": {"type": "keyword"},
        }
    }
    string_template = client.indices.created["mappings"]["dynamic_templates"][1]
    assert string_template == {
        "metadata_strings_as_keyword": {
            "path_match": "metadata.*",
            "match_mapping_type": "string",
            "mapping": {"type": "keyword"},
        }
    }
    array_marker = client.indices.created["mappings"]["properties"]["metadata_array_fields"]
    assert array_marker == {"type": "keyword"}


def test_existing_index_gets_array_marker_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient(index_exists=True)

    def create_client(*_args: object, **_kwargs: object) -> _FakeClient:
        return client

    elasticsearch = ModuleType("elasticsearch")
    elasticsearch.Elasticsearch = create_client
    monkeypatch.setitem(sys.modules, "elasticsearch", elasticsearch)

    store = ElasticsearchFulltextStore(index="memory_l0")
    assert store.client is client
    assert client.indices.created is None
    assert client.indices.updated == {
        "index": "memory_l0",
        "properties": {
            "metadata_array_fields": {"type": "keyword"},
            "scope_version": {"type": "keyword"},
        },
    }


def test_concurrent_index_creation_tolerates_already_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    client.indices.create_error = RuntimeError(
        "resource_already_exists_exception: index already exists"
    )

    def create_client(*_args: object, **_kwargs: object) -> _FakeClient:
        return client

    elasticsearch = ModuleType("elasticsearch")
    elasticsearch.Elasticsearch = create_client
    monkeypatch.setitem(sys.modules, "elasticsearch", elasticsearch)

    store = ElasticsearchFulltextStore(index="memory_l0")
    assert store.client is client
    assert client.indices.created is None
    assert client.indices.updated == {
        "index": "memory_l0",
        "properties": {
            "metadata_array_fields": {"type": "keyword"},
            "scope_version": {"type": "keyword"},
        },
    }


def test_index_creation_other_error_wraps_backend_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    client.indices.create_error = RuntimeError("connection failed")

    def create_client(*_args: object, **_kwargs: object) -> _FakeClient:
        return client

    elasticsearch = ModuleType("elasticsearch")
    elasticsearch.Elasticsearch = create_client
    monkeypatch.setitem(sys.modules, "elasticsearch", elasticsearch)

    store = ElasticsearchFulltextStore(index="memory_l0")
    with pytest.raises(BackendError, match="elasticsearch connect: connection failed"):
        store.client
    assert client.indices.updated is None


def test_source_records_array_metadata_keys_without_exposing_them_as_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()

    def create_client(*_args: object, **_kwargs: object) -> _FakeClient:
        return client

    elasticsearch = ModuleType("elasticsearch")
    elasticsearch.Elasticsearch = create_client
    monkeypatch.setitem(sys.modules, "elasticsearch", elasticsearch)

    store = ElasticsearchFulltextStore()
    scope = Scope(org="acme")
    metadata = {"project": "alpha", "tags": ["work", "urgent"]}
    store.insert(
        scope,
        [Document(id="a", text="doc", metadata=metadata)],
    )

    source = next(iter(client.documents.values()))
    assert source["metadata"] == metadata
    assert source["metadata_array_fields"] == ["tags"]
    assert store.get(scope, ["a"])[0].metadata == metadata


def test_search_filters_stopwords_from_es_analyzed_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    client.indices.analyze_tokens = ["这", "本书", "是", "讲", "什么", "的"]

    def create_client(*_args: object, **_kwargs: object) -> _FakeClient:
        return client

    elasticsearch = ModuleType("elasticsearch")
    elasticsearch.Elasticsearch = create_client
    monkeypatch.setitem(sys.modules, "elasticsearch", elasticsearch)

    store = ElasticsearchFulltextStore(index="memory_zh")
    result = store.search(Scope(org="acme"), TextQuery(text="这本书是讲什么的"))

    assert result == []
    assert client.indices.analyzed == {
        "index": "memory_zh",
        "field": "text",
        "text": "这本书是讲什么的",
    }
    keyword_query = client.searches[0]["query"]["bool"]["must"][0]
    assert keyword_query == {
        "bool": {
            "should": [
                {"term": {"text": "本书"}},
                {"term": {"text": "讲"}},
                {"term": {"text": "什么"}},
            ],
            "minimum_should_match": 1,
        }
    }


def test_search_returns_empty_when_query_contains_only_stopwords(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    client.indices.analyze_tokens = ["这", "是", "的"]

    def create_client(*_args: object, **_kwargs: object) -> _FakeClient:
        return client

    elasticsearch = ModuleType("elasticsearch")
    elasticsearch.Elasticsearch = create_client
    monkeypatch.setitem(sys.modules, "elasticsearch", elasticsearch)

    store = ElasticsearchFulltextStore(index="memory_zh")
    result = store.search(Scope(org="acme"), TextQuery(text="这是的"))

    assert result == []
    assert client.searches == []


def _store_with_fake_client(
    monkeypatch: pytest.MonkeyPatch, client: _FakeClient
) -> ElasticsearchFulltextStore:
    def create_client(*_args: object, **_kwargs: object) -> _FakeClient:
        return client

    elasticsearch = ModuleType("elasticsearch")
    elasticsearch.Elasticsearch = create_client
    monkeypatch.setitem(sys.modules, "elasticsearch", elasticsearch)
    store = ElasticsearchFulltextStore(index="memory_ft")
    assert store.client is client
    return store


def test_delete_uses_realtime_bulk_delete_by_physical_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """delete 必须走按物理 _id 的 bulk delete（实时可见），不得用 delete_by_query。

    delete_by_query 是搜索类 API，只能看到已 refresh 的文档；与 insert 的 bulk
    create（实时可见）组合时，"写入后 ~1s 内删后重建" 会静默删 0 条并 409。
    不存在的 id 走 not_found（不置 errors、不抛错），幂等契约保持。
    """
    client = _FakeClient()
    store = _store_with_fake_client(monkeypatch, client)
    scope = Scope(org="acme", space="s1", user="u1", agent="a1", session="ss1")

    store.insert(scope, [Document(id="m1", text="hello", metadata={})])
    store.delete(scope, ["m1"])
    store.delete(scope, ["m1", "never-existed"])  # 已删 + 从未存在：均不得抛错

    assert client.delete_by_queries == [], "delete 不得走 delete_by_query（近实时可见性缝隙）"
    assert len(client.bulk_calls) == 3, "delete 应各发起一次 bulk 调用"
    delete_call = client.bulk_calls[1]
    doc_id = getattr(type(store), "_doc_id")(scope, "m1")
    assert delete_call["operations"] == [
        {"delete": {"_index": "memory_ft", "_id": doc_id}}
    ], "按物理 _id 精确删，隔离由 _doc_id 的五段 scope 编码保证"
    assert delete_call["refresh"] == "false", "refresh 参数透传"


def test_delete_raises_backend_error_on_failed_bulk_item(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """bulk 置 errors 时，非 not_found 的失败项必须抛 BackendError。"""
    client = _FakeClient()
    client.bulk_failures = [[{"delete": {"_id": "x", "status": 500, "error": "boom"}}]]
    store = _store_with_fake_client(monkeypatch, client)

    with pytest.raises(BackendError, match="elasticsearch delete failed"):
        store.delete(Scope(org="acme"), ["m1"])


def test_debug_trace_records_the_executed_elasticsearch_syntax(monkeypatch):
    from jiuwen_memory.common.bootstrap import register_plugins
    from jiuwen_memory.common.trace import begin_trace, end_trace

    register_plugins()
    client = _FakeClient()
    client.indices.analyze_tokens = ["coffee"]
    store = _store_with_fake_client(monkeypatch, client)
    token = begin_trace("memory", level="debug")
    try:
        store.search(Scope(org="o"), TextQuery(text="coffee", top_k=4))
    finally:
        snapshot = end_trace(token)
    (node,) = snapshot["spans"]
    assert node["stage"] == "recall_syntax"
    assert node["data"]["size"] == client.searches[0]["size"] == 4
    assert node["data"]["query"]["bool"]["must"], "DSL 不能只记录长度或方法名"
    assert node["data"]["index"] == client.searches[0]["index"]


def test_search_prunes_source_to_logical_id(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient()
    client.indices.analyze_tokens = ["coffee"]
    store = _store_with_fake_client(monkeypatch, client)
    scope = Scope(org="acme", user="u1")
    store.insert(scope, [Document(id="d1", text="long coffee text", metadata={"unit_id": "u1"})])
    phys_id, stored = next(iter(client.documents.items()))
    client.search_hits = [
        {"_id": phys_id, "_score": 3.5, "_source": stored},
        {"_id": "acme::u1:::fallback-id", "_score": 1.2, "_source": {}},
    ]

    hits = store.search(scope, TextQuery(text="coffee", top_k=5))

    assert hits == [
        ScoredID(id="d1", score=3.5),
        ScoredID(id="fallback-id", score=1.2),
    ]
    assert client.searches[0]["source"] == ["logical_id"]
    assert client.mget_calls == []


def test_record_ids_for_units_uses_source_logical_id_for_hashed_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超长物理 ID 改用摘要后无法反解，记录查找必须从 ``_source.logical_id`` 取逻辑 ID。"""
    client = _FakeClient()
    store = _store_with_fake_client(monkeypatch, client)
    scope = Scope(org="a" * 495)
    logical_id = "d" * 6
    store.insert(
        scope,
        [Document(id=logical_id, text="coffee", metadata={"unit_id": "u1"})],
    )
    physical_id = next(iter(client.documents))
    assert len(physical_id.encode("utf-8")) <= 512
    client.search_hits = [
        {
            "_id": physical_id,
            "_source": {"logical_id": logical_id, "metadata": {"unit_id": "u1"}},
        }
    ]

    assert store.record_ids_for_units(scope, ["u1"]) == {"u1": [logical_id]}
    assert client.searches[0]["source"] == ["metadata.unit_id", "logical_id"]


def test_recall_with_metadata_prunes_source_and_flattens_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    client.indices.analyze_tokens = ["coffee"]
    store = _store_with_fake_client(monkeypatch, client)
    scope = Scope(org="acme", user="u1")
    metadata = {
        "unit_id": "unit-1",
        "entities": ["Alice", "Cafe"],
        "system_metadata.message_role": "user",
        "user_metadata.project": "alpha",
        "custom_tag": "vip",
    }
    store.insert(scope, [Document(id="d1", text="x" * 5000, metadata=metadata)])
    phys_id, stored = next(iter(client.documents.items()))
    client.search_hits = [{"_id": phys_id, "_score": 4.2, "_source": stored}]

    hits = store.recall(scope, TextQuery(text="coffee", top_k=5), output_fields=["metadata"])

    assert hits == [ScoredHit(id="d1", score=4.2, metadata=metadata)]
    assert client.searches[0]["source"] == ["logical_id", "metadata"]
    assert client.mget_calls == []
    assert store.get(scope, ["d1"])[0].metadata == hits[0].metadata


@pytest.mark.parametrize("output_fields", [None, []])
def test_recall_without_metadata_prunes_source_and_omits_metadata(
    monkeypatch: pytest.MonkeyPatch,
    output_fields: list[str] | None,
) -> None:
    client = _FakeClient()
    client.indices.analyze_tokens = ["coffee"]
    store = _store_with_fake_client(monkeypatch, client)
    scope = Scope(org="acme")
    store.insert(scope, [Document(id="d1", text="coffee", metadata={"unit_id": "u1"})])
    phys_id, stored = next(iter(client.documents.items()))
    client.search_hits = [{"_id": phys_id, "_score": 2.0, "_source": stored}]

    hits = store.recall(scope, TextQuery(text="coffee", top_k=5), output_fields=output_fields)

    assert hits == [ScoredHit(id="d1", score=2.0, metadata={})]
    assert client.searches[0]["source"] == ["logical_id"]
    assert client.mget_calls == []


def test_recall_ignores_unknown_output_fields_and_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _FakeClient()
    client.indices.analyze_tokens = ["coffee"]
    store = _store_with_fake_client(monkeypatch, client)
    scope = Scope(org="acme")
    store.insert(scope, [Document(id="d1", text="coffee", metadata={"unit_id": "u1"})])
    phys_id, stored = next(iter(client.documents.items()))
    client.search_hits = [{"_id": phys_id, "_score": 2.5, "_source": stored}]

    with caplog.at_level("INFO"):
        with_meta = store.recall(
            scope, TextQuery(text="coffee", top_k=5), output_fields=["metadata", "text"]
        )
        without_meta = store.recall(
            scope, TextQuery(text="coffee", top_k=5), output_fields=["text"]
        )

    assert with_meta == [ScoredHit(id="d1", score=2.5, metadata={"unit_id": "u1"})]
    assert without_meta == [ScoredHit(id="d1", score=2.5, metadata={})]
    assert client.searches[0]["source"] == ["logical_id", "metadata"]
    assert client.searches[1]["source"] == ["logical_id"]
    assert "ignoring ['text']" in caplog.text


def test_keyword_recaller_uses_es_recall_without_mget_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    client.indices.analyze_tokens = ["coffee"]
    store = _store_with_fake_client(monkeypatch, client)
    scope = Scope(org="acme", user="u1")
    store.insert(
        scope,
        [
            Document(id="u1-c1", text="coffee " * 400, metadata={"unit_id": "u1"}),
            Document(id="u1-c2", text="coffee " * 400, metadata={"unit_id": "u1"}),
            Document(id="u2-c1", text="coffee " * 400, metadata={"unit_id": "u2"}),
        ],
    )
    items = list(client.documents.items())
    client.search_hits = [
        {"_id": items[0][0], "_score": 1.5, "_source": items[0][1]},
        {"_id": items[1][0], "_score": 4.0, "_source": items[1][1]},
        {"_id": items[2][0], "_score": 2.5, "_source": items[2][1]},
    ]
    recaller = KeywordRecaller(CompositeStoreManager(fulltext=store))

    units = recaller.recall(scope, ParsedQuery(raw="coffee"), top_k=5)

    assert [(u.unit_id, u.score, u.channel) for u in units] == [
        ("u1", 4.0, RecallChannel.KEYWORD),
        ("u2", 2.5, RecallChannel.KEYWORD),
    ]
    assert len(client.searches) == 1
    assert client.searches[0]["source"] == ["logical_id", "metadata"]
    assert client.mget_calls == [], "ES recall 不得回退触发 mget 拉正文"


def test_update_missing_id_check_disables_mget_source(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient()
    store = _store_with_fake_client(monkeypatch, client)
    scope = Scope(org="acme")
    store.insert(scope, [Document(id="d1", text="old", metadata={"unit_id": "d1"})])

    store.update(scope, [Document(id="d1", text="new", metadata={"unit_id": "d1"})])

    assert len(client.mget_calls) == 1
    assert client.mget_calls[0]["source"] is False


def test_debug_trace_records_syntax_on_recall(monkeypatch: pytest.MonkeyPatch) -> None:
    from jiuwen_memory.common.bootstrap import register_plugins
    from jiuwen_memory.common.trace import begin_trace, end_trace

    register_plugins()
    client = _FakeClient()
    client.indices.analyze_tokens = ["coffee"]
    store = _store_with_fake_client(monkeypatch, client)
    token = begin_trace("memory", level="debug")
    try:
        store.recall(Scope(org="o"), TextQuery(text="coffee", top_k=4), output_fields=["metadata"])
    finally:
        snapshot = end_trace(token)
    (node,) = snapshot["spans"]
    assert node["stage"] == "recall_syntax"
    assert node["data"]["size"] == client.searches[0]["size"] == 4
    assert node["data"]["index"] == client.searches[0]["index"]
