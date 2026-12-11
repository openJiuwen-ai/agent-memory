# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""F11：ES 客户端版本兼容层单测。

覆盖 ``_es_client`` 的四个组成件：
- ``Es7Client`` 7.x 翻译正确性（body 形状 / NDJSON 拼接 / ``_source`` 归一）；
- ``probe_es_server_major`` httpx 探测（版本解析 / 不可达 / 缺 version）；
- ``resolve_api_style`` 三取值分支（显式直通不探测 / auto 探测 / 非法值）；
- ``verify_client_major_version`` 已装客户端版本校验（错配 fail-fast 文案）。
"""

from __future__ import annotations

import base64
import json
import sys
import types
from typing import Any

import httpx
import pytest

from jiuwen_memory.common.errors import BackendError, ValidationError
from jiuwen_memory.storage import _es_client as es_client_module
from jiuwen_memory.storage._es_client import (
    Es7Client,
    build_es_client,
    probe_es_server_major,
    resolve_api_style,
    verify_client_major_version,
)
from tests.support.whitebox import private

pytestmark = pytest.mark.unit


# --------------------------------------------------------------- Es7Client 翻译


class _FakeIndicesCore:
    def __init__(self, calls: list[tuple]) -> None:
        self._calls = calls

    def exists(self, *, index: str) -> bool:
        self._calls.append(("indices.exists", index, None))
        return True

    def refresh(self, *, index: str) -> dict[str, Any]:
        self._calls.append(("indices.refresh", index, None))
        return {}

    def delete(self, *, index: str, ignore_unavailable: bool | None = None) -> dict[str, Any]:
        self._calls.append(("indices.delete", index, ignore_unavailable))
        return {}

    def get_mapping(self, *, index: str) -> dict[str, Any]:
        self._calls.append(("indices.get_mapping", index, None))
        return {index: {"mappings": {}}}

    def analyze(
        self, *, index: str, field: str | None = None, text: str | None = None,
        body: dict | None = None,
    ) -> dict[str, Any]:
        effective_field = field or (body or {}).get("field")
        effective_text = text or (body or {}).get("text")
        self._calls.append(("indices.analyze", index, (effective_field, effective_text)))
        return {"tokens": [{"token": effective_text}]}

    def create(self, *, index: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        self._calls.append(("indices.create", index, body))
        return {}

    def put_mapping(self, *, index: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        self._calls.append(("indices.put_mapping", index, body))
        return {}


class _FakeEsCore:
    """记录调用的假 7.x 客户端（签名按 elasticsearch-py 7.17 的 body 风格）。"""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.indices = _FakeIndicesCore(self.calls)

    def search(
        self, *, index: str | None = None, body: dict | None = None, routing: str | None = None
    ) -> dict[str, Any]:
        self.calls.append(("search", index, body, routing))
        return {"hits": {"hits": []}}

    def mget(
        self,
        *,
        index: str | None = None,
        body: dict | None = None,
        _source: bool | None = None,
        _source_includes: list[str] | None = None,
    ) -> dict[str, Any]:
        self.calls.append(
            ("mget", index, body, {"_source": _source, "_source_includes": _source_includes})
        )
        return {"docs": []}

    def bulk(
        self,
        *,
        body: Any = None,
        refresh: str | None = None,
        routing: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append(("bulk", body, refresh, routing))
        return {"errors": False, "items": []}

    def ping(self) -> bool:
        self.calls.append(("ping",))
        return True


def test_es7_client_search_translates_full_signature_to_body() -> None:
    core = _FakeEsCore()
    client = Es7Client(core)

    client.search(
        index="idx",
        query={"bool": {"filter": []}},
        size=10,
        source=["logical_id"],
        from_=20,
        track_total_hits=True,
        sort=["_doc"],
        routing="r1",
    )

    kind, index, body, routing = core.calls[0]
    assert kind == "search", "应走内层 search"
    assert index == "idx"
    assert body == {
        "query": {"bool": {"filter": []}},
        "size": 10,
        "_source": ["logical_id"],
        "from": 20,
        "track_total_hits": True,
        "sort": ["_doc"],
    }, "8.x 签名必须整体翻译进 7.x 的 body"
    assert routing == "r1"


def test_es7_client_normalizes_source_and_underscore_source_aliases() -> None:
    core = _FakeEsCore()
    client = Es7Client(core)

    client.search(index="idx", query={"match_all": {}}, source=["logical_id"], size=1)
    client.search(index="idx", query={"match_all": {}}, _source=True, size=1)

    first_body = core.calls[0][2]
    second_body = core.calls[1][2]
    assert first_body["_source"] == ["logical_id"], "source= 必须归一到 body._source"
    assert second_body["_source"] is True, "_source= 必须归一到 body._source"


def test_es7_client_mget_translates_source_to_query_params() -> None:
    core = _FakeEsCore()
    client = Es7Client(core)

    client.mget(index="idx", ids=["a", "b"], source=False)
    client.mget(index="idx", ids=["a"], source=["logical_id"])

    first_kind, first_index, first_body, first_query = core.calls[0]
    assert first_kind == "mget"
    assert first_body == {"ids": ["a", "b"]}, "7.10 的 mget body 只承载 ids"
    assert first_query["_source"] is False, "布尔 _source 必须走 query 参数（body 不认）"

    _, _, second_body, second_query = core.calls[1]
    assert second_body == {"ids": ["a"]}
    assert second_query["_source_includes"] == ["logical_id"], "字段列表走 _source_includes"


def test_es7_client_bulk_serializes_operations_to_ndjson() -> None:
    core = _FakeEsCore()
    client = Es7Client(core)
    ops = [{"create": {"_index": "idx", "_id": "a"}}, {"text": "你好"}]

    client.bulk(operations=ops, refresh="wait_for", routing="r1")

    kind, body, refresh, routing = core.calls[0]
    assert kind == "bulk"
    assert isinstance(body, str), "bulk 必须自行组装 NDJSON 字符串"
    lines = [json.loads(line) for line in body.splitlines()]
    assert lines == ops, "NDJSON 逐行解析应还原操作列表"
    assert body.endswith("\n"), "NDJSON 必须以换行结尾"
    assert refresh == "wait_for"
    assert routing == "r1"


def test_es7_client_bulk_without_operations_raises() -> None:
    client = Es7Client(_FakeEsCore())
    with pytest.raises(ValidationError, match="operations"):
        client.bulk(refresh="false")


def test_es7_client_indices_create_and_put_mapping_use_body() -> None:
    core = _FakeEsCore()
    client = Es7Client(core)

    client.indices.create(
        index="idx", mappings={"properties": {"text": {"type": "text"}}},
        settings={"number_of_shards": 1},
    )
    client.indices.put_mapping(index="idx", properties={"marker": {"type": "keyword"}})

    create_call = core.calls[0]
    put_call = core.calls[1]
    assert create_call[0] == "indices.create"
    assert create_call[2] == {
        "mappings": {"properties": {"text": {"type": "text"}}},
        "settings": {"number_of_shards": 1},
    }, "mappings/settings 必须进 body"
    assert put_call[0] == "indices.put_mapping"
    assert put_call[2] == {"properties": {"marker": {"type": "keyword"}}}


def test_es7_client_indices_passthrough_methods_unchanged() -> None:
    core = _FakeEsCore()
    client = Es7Client(core)

    assert client.ping() is True
    assert client.indices.exists(index="idx") is True
    client.indices.refresh(index="idx")
    client.indices.analyze(index="idx", field="text", text="你好")
    client.indices.get_mapping(index="idx")
    client.indices.delete(index="idx", ignore_unavailable=True)

    kinds = [call[0] for call in core.calls]
    assert kinds == [
        "ping",
        "indices.exists",
        "indices.refresh",
        "indices.analyze",
        "indices.get_mapping",
        "indices.delete",
    ], "无签名差异的方法必须原样转发"


# --------------------------------------------------------------- 版本号解析


def test_parse_major_accepts_tuple_string_and_none() -> None:
    parse_major = private(es_client_module, "_parse_major")
    assert parse_major((7, 17, 9)) == 7
    assert parse_major("7.17.9") == 7
    assert parse_major("8.13.4") == 8
    assert parse_major(7) == 7
    assert parse_major("not-a-version") is None
    assert parse_major(()) is None
    assert parse_major(None) is None


def test_installed_major_reads_module_attributes(monkeypatch: pytest.MonkeyPatch) -> None:
    installed_major = private(es_client_module, "_installed_client_major_version")
    fake7 = types.SimpleNamespace(__version__=(7, 17, 9))
    monkeypatch.setitem(sys.modules, "elasticsearch", fake7)
    assert installed_major() == 7

    fake8 = types.SimpleNamespace(__versionstr__="8.13.4")
    monkeypatch.setitem(sys.modules, "elasticsearch", fake8)
    assert installed_major() == 8


# --------------------------------------------------------------- 版本校验


def test_verify_mismatch_fails_fast_with_install_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(es_client_module, "_installed_client_major_version", lambda: 8)
    with pytest.raises(BackendError, match=r"elasticsearch>=7\.17,<8"):
        verify_client_major_version("7", backend="elasticsearch fulltext")

    monkeypatch.setattr(es_client_module, "_installed_client_major_version", lambda: 7)
    with pytest.raises(BackendError, match=r"elasticsearch>=8,<9"):
        verify_client_major_version("8", backend="elasticsearch entity")


def test_verify_matching_versions_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(es_client_module, "_installed_client_major_version", lambda: 7)
    verify_client_major_version("7")  # 不抛即通过

    monkeypatch.setattr(es_client_module, "_installed_client_major_version", lambda: 8)
    verify_client_major_version("8")


def test_verify_not_installed_raises_backend_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(es_client_module, "_installed_client_major_version", lambda: None)
    with pytest.raises(BackendError, match="not installed"):
        verify_client_major_version("7")


# --------------------------------------------------------------- 服务端探测


def _transport(
    payload: Any = None, status: int = 200, error: Exception | None = None
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if error is not None:
            raise error
        return httpx.Response(status, json=payload)

    return httpx.MockTransport(handler)


def test_probe_parses_7_10_and_8_13_versions() -> None:
    seven = _transport({"version": {"number": "7.10.2"}, "tagline": "You Know, for Search"})
    eight = _transport({"version": {"number": "8.13.4"}, "tagline": "You Know, for Search"})
    assert probe_es_server_major("http://es:9200", transport=seven) == 7
    assert probe_es_server_major(["http://es:9200", "http://es2:9200"], transport=eight) == 8


def test_probe_carries_credentials_matching_es_auth_semantics() -> None:
    """凭据随探测发送且符合 ES 认证协议。

    handler 按服务端语义校验 ``Authorization`` 头（basic 为
    ``Basic base64(user:pass)``；api_key 为 ``ApiKey <token>`` 原样——
    客户端约定字符串已是编码后 token），错头/缺头一律 401——修复前的
    ``ApiKey`` 自定义头 + 双重 base64 会在本用例直接失败。
    """
    expected_basic = "Basic " + base64.b64encode(b"user:pass").decode("ascii")

    def basic_handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization", "") == expected_basic:
            return httpx.Response(200, json={"version": {"number": "7.10.2"}})
        return httpx.Response(401, json={"error": "unauthorized"})

    api_token = "aWRfc2VjcmV0"  # 任意已编码 token：客户端约定原样透传
    expected_api_key = f"ApiKey {api_token}"

    def api_key_handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization", "") == expected_api_key:
            return httpx.Response(200, json={"version": {"number": "8.13.4"}})
        return httpx.Response(401, json={"error": "unauthorized"})

    assert (
        probe_es_server_major(
            "http://es:9200", auth=("user", "pass"),
            transport=httpx.MockTransport(basic_handler),
        )
        == 7
    ), "basic 凭据必须以 ES 语义的 Authorization 头发送"

    assert (
        probe_es_server_major(
            "http://es:9200", auth=api_token,
            transport=httpx.MockTransport(api_key_handler),
        )
        == 8
    ), "api_key 必须以 Authorization: ApiKey <token> 原样发送"


def test_probe_unauthorized_hints_explicit_api_style() -> None:
    unauthorized = _transport({"error": "unauthorized"}, status=401)
    with pytest.raises(BackendError, match="api_style: 7/8"):
        probe_es_server_major("http://es:9200", transport=unauthorized)

    with_credentials = _transport({"error": "forbidden"}, status=403)
    with pytest.raises(BackendError, match="已携带配置的凭据仍被拒"):
        probe_es_server_major(
            "http://es:9200", auth=("user", "pass"), transport=with_credentials
        )


def test_probe_falls_through_to_next_host_in_order() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url.host))
        if str(request.url).startswith("http://a"):
            raise httpx.ConnectError("node down")
        return httpx.Response(200, json={"version": {"number": "8.13.4"}})

    transport = httpx.MockTransport(handler)
    # 按序尝试：首节点连接失败不终止，次节点接管探测。
    assert (
        probe_es_server_major(["http://a:9200", "http://b:9200"], transport=transport)
        == 8
    )
    assert seen == ["a", "b"], "探测必须按序尝试，首节点失败后落到次节点"


def test_probe_unreachable_raises_backend_error() -> None:
    transport = _transport(error=httpx.ConnectError("connection refused"))
    with pytest.raises(BackendError, match="无法探测"):
        probe_es_server_major("http://es:9200", transport=transport)


def test_probe_non_2xx_and_missing_version_raise_backend_error() -> None:
    transport = _transport({"error": "cluster not ready"}, status=503)
    with pytest.raises(BackendError, match="无法探测"):
        probe_es_server_major("http://es:9200", transport=transport)

    no_version = _transport({"name": "node-1", "tagline": "You Know, for Search"})
    with pytest.raises(BackendError, match="version.number"):
        probe_es_server_major("http://es:9200", transport=no_version)


# --------------------------------------------------------------- 风格解析


def test_resolve_explicit_style_skips_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    def _must_not_probe(**_: Any) -> int:
        raise AssertionError("显式 api_style 不得触发服务端探测")

    monkeypatch.setattr(es_client_module, "probe_es_server_major", _must_not_probe)
    assert resolve_api_style("7", hosts="http://es:9200") == "7"
    assert resolve_api_style("8", hosts="http://es:9200") == "8"


def test_resolve_default_is_8_without_probing(monkeypatch: pytest.MonkeyPatch) -> None:
    """缺省（None/空串）默认走 8 且不探测——存量用户装配零网络依赖。"""

    def _must_not_probe(*_: Any, **__: Any) -> int:
        raise AssertionError("缺省不得触发服务端探测")

    monkeypatch.setattr(es_client_module, "probe_es_server_major", _must_not_probe)
    assert resolve_api_style(None, hosts="http://es:9200") == "8"
    assert resolve_api_style("", hosts="http://es:9200") == "8"


def test_resolve_explicit_auto_probes_server_major(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(es_client_module, "probe_es_server_major", lambda *a, **k: 7)
    assert resolve_api_style("auto", hosts="http://es:9200") == "7"

    monkeypatch.setattr(es_client_module, "probe_es_server_major", lambda *a, **k: 8)
    assert resolve_api_style("auto", hosts="http://es:9200") == "8"


def test_resolve_auto_rejects_major_below_7(monkeypatch: pytest.MonkeyPatch) -> None:
    """ES 6.x / OpenSearch（version 1.x~3.x）不得被静默路由到 7 路径。"""
    monkeypatch.setattr(es_client_module, "probe_es_server_major", lambda *a, **k: 6)
    with pytest.raises(BackendError, match="不支持的 Elasticsearch 版本|7.10"):
        resolve_api_style("auto", hosts="http://es:9200")

    monkeypatch.setattr(es_client_module, "probe_es_server_major", lambda *a, **k: 2)
    with pytest.raises(BackendError, match="OpenSearch"):
        resolve_api_style("auto", hosts="http://es:9200")


def test_resolve_invalid_style_raises_validation_error() -> None:
    with pytest.raises(ValidationError, match="api_style"):
        resolve_api_style("9", hosts="http://es:9200")


# --------------------------------------------------------------- 客户端构造


class _RecordingEsClass:
    instances: list[_RecordingEsClass] = []

    def __init__(self, hosts: Any, **kwargs: Any) -> None:
        self.hosts = hosts
        self.kwargs = kwargs
        _RecordingEsClass.instances.append(self)


@pytest.fixture(autouse=True)
def _reset_recording() -> None:
    _RecordingEsClass.instances.clear()


def test_build_es_client_style_7_wraps_es7_client_with_http_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sys.modules, "elasticsearch", types.SimpleNamespace(Elasticsearch=_RecordingEsClass)
    )
    client = build_es_client(
        ["http://es:9200"],
        style="7",
        auth={"username": "u", "password": "p", "api_key": None},
        options={"request_timeout": 10},
        backend="elasticsearch fulltext",
    )

    assert isinstance(client, Es7Client), "7 风格必须经 Es7Client 适配包装"
    inner = _RecordingEsClass.instances[0]
    assert inner.kwargs["http_auth"] == ("u", "p"), "7.x 认证参数是 http_auth"
    assert "basic_auth" not in inner.kwargs
    assert inner.kwargs["request_timeout"] == 10
    assert private(client, "_client") is inner


def test_build_es_client_style_8_returns_native_client_with_basic_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sys.modules, "elasticsearch", types.SimpleNamespace(Elasticsearch=_RecordingEsClass)
    )
    client = build_es_client(
        "http://es:9200",
        style="8",
        auth={"username": "u", "password": "p", "api_key": None},
        options={},
    )

    assert client is _RecordingEsClass.instances[0], "8 风格直接返回官方客户端"
    assert client.kwargs["basic_auth"] == ("u", "p"), "8.x 认证参数是 basic_auth"
    assert "http_auth" not in client.kwargs


def test_build_es_client_api_key_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sys.modules, "elasticsearch", types.SimpleNamespace(Elasticsearch=_RecordingEsClass)
    )
    for style in ("7", "8"):
        build_es_client(
            "http://es:9200",
            style=style,
            auth={"username": None, "password": None, "api_key": "id:secret"},
            options={},
        )
    for inner in _RecordingEsClass.instances:
        assert inner.kwargs["api_key"] == "id:secret", "api_key 字符串形态两版同形透传"


def test_build_es_client_missing_dependency_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "elasticsearch", None)
    with pytest.raises(BackendError, match="not installed"):
        build_es_client("http://es:9200", style="7", auth={}, options={})


# --------------------------------------------------------------- fulltext builder 路由


def _patch_builder_shell(monkeypatch: pytest.MonkeyPatch, probe: Any = None) -> list[str]:
    """builder 单测的公共桩：拦探测（可选）、记录 verify、preload 置空。"""
    if probe is not None:
        monkeypatch.setattr(es_client_module, "probe_es_server_major", probe)
    verified: list[str] = []
    from jiuwen_memory.storage.fulltext_impl import elasticsearch_fulltext as es_store

    monkeypatch.setattr(
        es_store, "verify_client_major_version", lambda style, **_: verified.append(style)
    )
    monkeypatch.setattr(es_store, "preload_backend", lambda *_, **__: None)
    return verified


def test_fulltext_builder_explicit_style_7_skips_probe_and_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _must_not_probe(**_: Any) -> int:
        raise AssertionError("显式 api_style 不得触发服务端探测")

    verified = _patch_builder_shell(monkeypatch, probe=_must_not_probe)
    from jiuwen_memory.config import AssemblyContext
    from jiuwen_memory.storage.fulltext import FulltextProducer

    store = FulltextProducer.build(
        "elasticsearch",
        {"hosts": "http://es:9200", "api_style": "7"},
        AssemblyContext(),
    )
    assert store is not None
    assert private(store, "_api_style") == "7", "显式 7 必须直通到 Store 实例"
    assert verified == ["7"], "装配期必须按选定风格校验客户端版本"


def test_fulltext_builder_auto_probes_and_routes_by_server_major(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verified = _patch_builder_shell(monkeypatch, probe=lambda *_, **__: 7)
    from jiuwen_memory.config import AssemblyContext
    from jiuwen_memory.storage.fulltext import FulltextProducer

    store = FulltextProducer.build(
        "elasticsearch",
        {"hosts": "http://es:9200", "api_style": "auto"},
        AssemblyContext(),
    )
    assert store is not None
    assert private(store, "_api_style") == "7", "auto 探测到 7.x 服务端必须走 7 路径"
    assert verified == ["7"]


def test_fulltext_builder_default_is_8_without_probing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不配置 api_style 的存量用户：默认 8、不探测、装配零网络。"""

    def _must_not_probe(*_: Any, **__: Any) -> int:
        raise AssertionError("缺省配置不得触发服务端探测")

    verified = _patch_builder_shell(monkeypatch, probe=_must_not_probe)
    from jiuwen_memory.config import AssemblyContext
    from jiuwen_memory.storage.fulltext import FulltextProducer

    store = FulltextProducer.build(
        "elasticsearch",
        {"hosts": "http://es:9200"},
        AssemblyContext(),
    )
    assert store is not None
    assert private(store, "_api_style") == "8"
    assert verified == ["8"]


def test_fulltext_builder_client_version_mismatch_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 真实 verify 路径（不置桩）：探测选 7 风格但已装 8.x 客户端 → 装配期
    # 报错带安装指引（文案同时覆盖"改配置"成因）。
    monkeypatch.setattr(es_client_module, "_installed_client_major_version", lambda: 8)
    monkeypatch.setattr(
        es_client_module, "probe_es_server_major", lambda *_, **__: 7
    )
    from jiuwen_memory.config import AssemblyContext
    from jiuwen_memory.storage.fulltext import FulltextProducer

    with pytest.raises(BackendError, match=r"elasticsearch>=7\.17,<8"):
        FulltextProducer.build(
            "elasticsearch",
            {"hosts": "http://es:9200", "api_style": "auto"},
            AssemblyContext(),
        )


# --------------------------------------------------------------- entity builder 路由


def test_entity_builder_client_version_mismatch_fails_fast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(es_client_module, "_installed_client_major_version", lambda: 7)
    from jiuwen_memory.config import AssemblyContext
    from jiuwen_memory.storage.entity_store import EntityStoreProducer

    with pytest.raises(BackendError, match=r"elasticsearch>=8,<9"):
        EntityStoreProducer.build(
            "elasticsearch",
            {"hosts": "http://es:9200", "api_style": "8"},
            AssemblyContext(),
        )


def test_entity_builder_without_hosts_returns_none_regardless_of_api_style(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _must_not_probe(**_: Any) -> int:
        raise AssertionError("未配 hosts 的降级路径不得触发服务端探测")

    monkeypatch.setattr(es_client_module, "probe_es_server_major", _must_not_probe)
    from jiuwen_memory.config import AssemblyContext
    from jiuwen_memory.storage.entity_store import EntityStoreProducer

    assert (
        EntityStoreProducer.build("elasticsearch", {"api_style": "auto"}, AssemblyContext())
        is None
    ), "hosts 未配时实体链路降级关闭，不受 api_style 影响"
