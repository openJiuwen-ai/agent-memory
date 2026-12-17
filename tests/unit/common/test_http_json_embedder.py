# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""No live credentials or network required."""

import json
import ssl
from unittest.mock import patch
from uuid import UUID

import pytest

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.egress import EgressInventory
from jiuwen_memory.common.embedder.embedder_impl import EmbedderProducer
from jiuwen_memory.common.errors import BackendError, HealthCheckError, ValidationError
from jiuwen_memory.config import AssemblyContext, Config
from jiuwen_memory.config.config_source import ConfigSourceProducer
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource

pytestmark = pytest.mark.unit

URL = "https://gateway.invalid:8443/v2/encode"
PARAMS = {
    "embedder_base_url": URL,
    "embedder_api_key": "mock-secret",
    "embedder_dim": "2",
    "embedder_model": "example-v1",
    "api_key_header": "X-Token",
    "headers": {"X-Client": "TEST"},
    "body": {"task": "search"},
    "fields": {"text": "sentence", "model": "engine", "request_id": "trace"},
    "success": {"path": ["meta", "code"], "equals": 200},
    "response": {
        "path": ["result", "values"],
        "decode_json_string": True,
        "unwrap_single_row": True,
    },
}


def build(**params):
    return EmbedderProducer.build("http_json", {**PARAMS, **params}, AssemblyContext())


def response(answer, status=200):
    return json.dumps({"meta": {"code": status}, "result": {"values": answer}}).encode()


@pytest.fixture
def conn():
    with patch(
        "jiuwen_memory.common.embedder.embedder_impl.http_json_embedder.HTTPSConnection"
    ) as c:
        resp = c.return_value.getresponse.return_value
        resp.status = 200
        resp.read.return_value = response("[[0.1, -1.5E-4]]")
        yield c


def test_gateway_declares_query_and_document_egress():
    settings = {"embedder": {"default": {"target": "http_json", "params": PARAMS}}}
    (row,) = EgressInventory.from_settings(settings).as_list()
    assert row["destination"] == URL
    assert row["sends"] == ["document", "query"]
    assert "mock-secret" not in str(row)


def test_single_text_gateway_from_yaml(conn):
    cfg = Config.from_yaml_str(
        """
        globals:
          embedder_base_url: ${GATEWAY}
          embedder_model: example-v2
          embedder_api_key: ${ACCESS_KEY}
          embedder_dim: ${DIM}
        embedder:
          default:
            target: http_json
            params:
              api_key_header: api_key
              headers: {client_id: DEMO}
              body: {operation: search}
              fields: {text: utterance, model: model, request_id: requestId}
              success: {path: [status], equals: 200}
              response: {path: [data, answer], decode_json_string: true, unwrap_single_row: true}
        """,
        GATEWAY=URL,
        ACCESS_KEY="test-only",
        DIM="768",
    )
    emb = EmbedderProducer.build_named("default", cfg.context())
    vector = [0.25, -1.5e-4] * 384
    conn.return_value.getresponse.return_value.read.return_value = json.dumps(
        {"status": 200, "data": {"answer": json.dumps([vector])}}
    ).encode()
    assert emb.dimension() == 768
    assert emb.embed_query("hi") == vector
    method, path, raw, headers = conn.return_value.request.call_args.args
    assert (method, path) == ("POST", "/v2/encode")
    assert headers == {
        "api_key": "test-only",
        "client_id": "DEMO",
        "Content-Type": "application/json",
    }
    body = json.loads(raw)
    assert UUID(body.pop("requestId")).version == 4
    assert body == {"model": "example-v2", "operation": "search", "utterance": "hi"}


def test_gateway_round_trip_and_order(conn):
    cfg = Config.from_dict({"embedder": {"default": {"target": "http_json", "params": PARAMS}}})
    emb = EmbedderProducer.build_named("default", cfg.context())
    assert emb.plugin_type() == PluginType.EMBEDDER and emb.dimension() == 2
    assert emb.embed([]) == []
    conn.assert_not_called()
    client = conn.return_value
    client.getresponse.return_value.read.side_effect = [
        response("[[0.1,-1.5E-4]]"),
        response([[3, 4]]),
        response([7, 8]),
    ]
    assert emb.embed(["你好", "hi"]) == [[0.1, -0.00015], [3.0, 4.0]]
    emb.health()
    assert conn.call_args.args == ("gateway.invalid", 8443)
    context = conn.call_args.kwargs["context"]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    ids = set()
    for call, expected in zip(
        client.request.call_args_list, ["你好", "hi", "health check"], strict=True
    ):
        method, path, body, headers = call.args
        assert (method, path) == ("POST", "/v2/encode")
        assert headers == {
            "X-Client": "TEST",
            "X-Token": "mock-secret",
            "Content-Type": "application/json",
        }
        data = json.loads(body)
        uid = UUID(data.pop("trace"))
        assert uid.version == 4
        ids.add(uid)
        assert data == {
            "engine": "example-v1",
            "task": "search",
            "sentence": expected,
        }
    assert len(ids) == client.close.call_count == 3


@pytest.mark.parametrize(
    "raw",
    [
        b"bad-secret",
        b"{}",
        b"null",
        response("bad-secret"),
        response(None),
        response("[[0.1,2]]", 403),
        response([[1, 2], [3, 4]]),
        response([False, 1]),
        response(["1", "2"]),
        response("[[NaN, 1]]"),
        response("[1e999,2]"),
        response([]),
        response([1]),
        response([1, 2, 3]),
        b"x" * (2 * 1024 * 1024 + 1),
    ],
    ids=lambda raw: str(len(raw)),
)
def test_no_partial_results_or_error_payloads(conn, raw):
    conn.return_value.getresponse.return_value.read.side_effect = [response([1, 2]), raw]
    with pytest.raises(BackendError) as exc:
        build().embed(["first", "private-text", "third"])
    assert "secret" not in str(exc.value) and "private-text" not in str(exc.value)
    assert conn.return_value.request.call_count == 2


def test_numeric_and_boolean_body_fields_keep_their_types(conn):
    body = {"scale": 0.5, "count": 3, "normalize": False}
    build(body=body).embed_query("test")
    payload = json.loads(conn.return_value.request.call_args.args[2])
    assert payload["normalize"] is False
    assert payload["count"] == 3 and payload["scale"] == 0.5


def test_mismatch_never_pads_or_truncates(conn):
    with pytest.raises(BackendError, match="expected 1024, got 2"):
        build(embedder_dim=1024).embed_query("test")


@pytest.mark.parametrize(
    "params",
    [
        {"embedder_base_url": "http://gateway.invalid/path"},
        {"embedder_base_url": "https://user:pw@gateway.invalid/path"},
        {"embedder_base_url": "https://gateway.invalid/in valid"},
        {"embedder_base_url": "https://gateway.invalid/encode\nnext"},
        {"embedder_base_url": "https://gateway.invalid/path?key=mock-secret"},
        {"embedder_base_url": "https://gateway.invalid/path#other"},
        {"embedder_base_url": "https://gateway.invalid:0/path"},
        {"embedder_base_url": "https://gateway.invalid/"},
        {"embedder_base_url": "https://gateway.invalid/路径"},
        {"embedder_base_url": ""},
        {"embedder_base_url": 1},
        {"embedder_api_key": ""},
        {"embedder_model": " "},
        {"headers": {"X-Client": "test\r\nx"}},
        {"headers": {"X-Token": "conflict"}},
        {"headers": {"Cookie": "a", "cookie": "b"}},
        {"headers": {"X-Bad:header": "a"}},
        {"headers": {"Transfer-Encoding": "bad"}},
        {"api_key_header": "Host"},
        {"api_key_header": "content-length"},
        {"api_key_header": "X-Key\n"},
        {"api_key_header": ""},
        {"fields": {"model": "engine"}},
        {"fields": {"text": "q", "extra": "other"}},
        {"fields": {"text": "q", "request_id": "q"}},
        {"fields": {"text": "task"}},
        {"success": {"path": ["code"]}},
        {"response": {"path": "result.values"}},
        {"response": {"path": [True]}},
        {"response": {"path": [-1]}},
        {"response": {"unwrap_single_row": "false"}},
        {"response": {"expression": "not supported"}},
        {"embedder_api_key": "mock-secret\n"},
        {"headers": {"X-Client": " untrimmed"}},
        {"headers": {"X-Client": "非 ASCII"}},
        {"body": {"task": ""}},
        {"body": {"scale": float("inf")}},
        {"embedder_dim": "１２"},
        {"embedder_dim": "1234567890"},
        {"embedder_dim": 0},
        {"embedder_dim": True},
        {"embedder_dim": 2.5},
        {"embedder_timeout": -1},
        {"embedder_ssl_verify": True, "embedder_ssl_ca_cert": "/missing/ca.pem"},
    ],
)
def test_invalid_config_does_not_send(conn, params):
    with pytest.raises(ValidationError) as exc:
        build(**params)
    assert "mock-secret" not in str(exc.value)
    conn.assert_not_called()


@pytest.mark.parametrize("status", [302, 401, 429, 503])
def test_http_failure_no_redirect_or_replay(conn, status):
    conn.return_value.getresponse.return_value.status = status
    with pytest.raises(HealthCheckError) as exc:
        build(embedder_max_retries=1).health()
    assert str(status) in str(exc.value.__cause__)
    assert conn.return_value.request.call_count == 1


def test_untrusted_certificate_is_not_retried(conn):
    client = conn.return_value
    client.connect.side_effect = ssl.SSLCertVerificationError("private details")
    with pytest.raises(BackendError, match="embedder_ssl_ca_cert") as exc:
        build(embedder_max_retries=2).embed_query("hi")
    assert "private details" not in str(exc.value)
    client.connect.assert_called_once()
    client.request.assert_not_called()
    client.close.assert_called_once()


def test_connect_retry_only(conn):
    client = conn.return_value
    client.connect.side_effect = [TimeoutError(), None]
    client.getresponse.side_effect = TimeoutError("mock-secret")
    with pytest.raises(BackendError, match="timed out") as exc:
        build(embedder_max_retries=2, embedder_timeout=20).embed_query("hi")
    assert "mock-secret" not in str(exc.value)
    assert client.connect.call_count == client.close.call_count == 2
    client.request.assert_called_once()
    client.sock.settimeout.assert_called_once_with(20)


def test_rotate_key_but_never_send_to_changed_url(conn):
    ctx = AssemblyContext()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    emb = EmbedderProducer.build("http_json", PARAMS, ctx)
    source.put("embedder.api_key", "rotated")
    source.put("embedder.model", "another-model")
    emb.embed_query("hi")
    args = conn.return_value.request.call_args.args
    assert args[3]["X-Token"] == "rotated"
    assert json.loads(args[2])["engine"] == "another-model"
    source.put("embedder.base_url", "https://other.invalid/path")
    with pytest.raises(ValidationError):
        emb.embed_query("hi")
    conn.return_value.request.assert_called_once()


def test_other_gateway_without_model_id_or_business_status(conn):
    params = dict(
        embedder_base_url=URL,
        embedder_dim=2,
        embedder_api_key="token",
        fields={"text": "input"},
        response={"path": ["items", 0, "embedding"]},
    )
    emb = EmbedderProducer.build("http_json", params, AssemblyContext())
    client = conn.return_value
    client.getresponse.return_value.read.return_value = b'{"items":[{"embedding":[0.5,1]}]}'
    assert emb.embed_query("search") == [0.5, 1.0]
    assert json.loads(client.request.call_args.args[2]) == {"input": "search"}
    assert client.request.call_args.args[3] == {
        "X-API-Key": "token",
        "Content-Type": "application/json",
    }


@pytest.mark.parametrize("raw", [b'"[1,2]"', b"[[1,2]]", b'{"value": [1,2]}'])
def test_root_vector_strict_by_default(conn, raw):
    emb = EmbedderProducer.build(
        "http_json",
        dict(embedder_base_url=URL, embedder_dim=2, embedder_api_key="token"),
        AssemblyContext(),
    )
    conn.return_value.getresponse.return_value.read.side_effect = [b"[3,4]", raw]
    assert emb.embed_query("hi") == [3.0, 4.0]
    with pytest.raises(BackendError):
        emb.embed_query("hi")


def test_boolean_success_does_not_accept_integer(conn):
    conn.return_value.getresponse.return_value.read.return_value = response([1, 2], 1)
    with pytest.raises(BackendError):
        build(success={"path": ["meta", "code"], "equals": True}).embed_query("x")


@pytest.mark.parametrize("value", ["true", "false", 1, 0, None, ""])
def test_skip_rejects_non_boolean_values(conn, value):
    with pytest.raises(ValidationError, match="skip_tls_verify"):
        build(skip_tls_verify=value)
    conn.assert_not_called()


@pytest.mark.parametrize("verify", [True, False])
def test_skip_is_instance_only_and_reversible(conn, verify):
    def request_context(params):
        cfg = Config.from_dict(
            {
                "globals": {"skip_tls_verify": True, "embedder_ssl_verify": verify},
                "embedder": {"default": {"target": "http_json", "params": {**PARAMS, **params}}},
            }
        )
        EmbedderProducer.build_named("default", cfg.context()).embed_query("hi")
        return conn.call_args.kwargs["context"]

    default = request_context({})
    with pytest.warns(RuntimeWarning, match="skip_tls_verify=true") as caught:
        test_context = request_context({"skip_tls_verify": True})
    assert "mock-secret" not in str(caught[0].message)
    assert test_context.verify_mode == ssl.CERT_NONE
    assert not test_context.check_hostname
    restored = request_context({"skip_tls_verify": False})
    for ctx in (default, restored, ssl.create_default_context()):
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname


def test_skip_rejects_conflicting_ca_and_plain_http(conn):
    with pytest.raises(ValidationError, match="conflicts"):
        build(skip_tls_verify=True, embedder_ssl_verify=True, embedder_ssl_ca_cert="/ca.pem")
    with pytest.raises(ValidationError, match="HTTPS"):
        build(skip_tls_verify=True, embedder_base_url="http://gateway.invalid/v2/encode")
    conn.assert_not_called()


def test_skip_cannot_forward_credentials_to_another_gateway(conn):
    ctx = AssemblyContext()
    source = DictConfigSource({})
    ConfigSourceProducer.put("default", source, ctx=ctx)
    with pytest.warns(RuntimeWarning, match="skip_tls_verify=true"):
        model = EmbedderProducer.build("http_json", {**PARAMS, "skip_tls_verify": True}, ctx)
    source.put("embedder.base_url", "https://other.invalid/encode")
    with pytest.raises(ValidationError):
        model.embed_query("hi")
    conn.assert_not_called()
