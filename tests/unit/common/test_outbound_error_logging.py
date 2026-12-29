"""出站模型调用错误日志只保留脱敏后的受控供应商诊断。"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import httpx
import openai
import pytest

from jiuwen_memory.common.embedder.embedder_impl.openai_embedder import OpenAIEmbedder
from jiuwen_memory.common.errors import BackendError, safe_outbound_error
from jiuwen_memory.common.reranker.reranker_impl.api_reranker import APIReranker

pytestmark = pytest.mark.unit

_EMBEDDER_LOGGER = "agent_memory.common.embedder.embedder_impl.openai_embedder"
_RERANKER_LOGGER = "agent_memory.common.reranker.reranker_impl.api_reranker"

_PRIVATE_INPUT = "private memory text 7f3a9c"
_PRIVATE_DOCUMENT = "private document 7f3a9c"


@pytest.fixture(autouse=True)
def _capture_library_logs(caplog, monkeypatch):
    """直接挂到库日志器，避免其他用例关闭 propagate 后读不到日志。"""
    logger = logging.getLogger("agent_memory")
    logger.addHandler(caplog.handler)
    monkeypatch.setattr(logger, "propagate", True)
    try:
        yield
    finally:
        logger.removeHandler(caplog.handler)


def _embedder_with_transport(handler) -> OpenAIEmbedder:
    embedder = OpenAIEmbedder(api_key="mock-key", dimension=4)
    client = openai.OpenAI(
        api_key="mock-key",
        base_url="https://provider.example/v1",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    setattr(embedder, "_client", client)
    setattr(embedder, "_client_fingerprint", ("mock-key", None, False, None))
    return embedder


def _reranker_with_transport(handler) -> APIReranker:
    return APIReranker(
        "rerank",
        "https://provider.example/v1",
        "secret",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _http_status_error(status_code: int, payload: object | None) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://provider.example/v1/embeddings")
    response = httpx.Response(status_code, json=payload, request=request)
    return httpx.HTTPStatusError("provider error", request=request, response=response)


def test_openai_embedder_status_error_log_keeps_controlled_diagnostics(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert _PRIVATE_INPUT.encode() in request.content
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "Model does not exist. api_key=supersecret",
                    "type": "invalid_request_error",
                    "code": "model_not_found",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed([_PRIVATE_INPUT])

    assert "OpenAIEmbedder: API error" in caplog.text
    assert "BadRequestError" in caplog.text
    assert "HTTP 400" in caplog.text
    assert "diagnosis=model_not_found" in caplog.text
    assert "code=model_not_found" in caplog.text
    assert "type=invalid_request_error" in caplog.text
    assert "reason=" not in caplog.text
    assert "Model does not exist" not in caplog.text
    assert "api_key" not in caplog.text
    assert "supersecret" not in caplog.text
    assert _PRIVATE_INPUT not in caplog.text


def test_openai_embedder_status_error_log_drops_echoed_input(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": f"Invalid input: {_PRIVATE_INPUT}",
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed([_PRIVATE_INPUT])

    assert "HTTP 400" in caplog.text
    assert "diagnosis=invalid_request" in caplog.text
    assert "code=invalid_request" in caplog.text
    assert "Invalid input" not in caplog.text
    assert "7f3a9c" not in caplog.text
    assert _PRIVATE_INPUT not in caplog.text


def test_openai_embedder_status_error_log_drops_echoed_error_code_and_type(caplog) -> None:
    echo = "7f3a9c56"

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "invalid request", "type": echo, "code": echo}},
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed([f"account {echo}"])

    assert "BadRequestError" in caplog.text
    assert "HTTP 400" in caplog.text
    assert "reason=" not in caplog.text
    assert "invalid request" not in caplog.text
    assert echo not in caplog.text


def test_openai_embedder_status_error_log_drops_partial_echo(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "Rejected value memory text 7f3a9c",
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed([_PRIVATE_INPUT])

    assert "HTTP 400" in caplog.text
    assert "code=invalid_request" in caplog.text
    assert "Rejected value" not in caplog.text
    assert "7f3a9c" not in caplog.text


def test_openai_embedder_status_error_log_keeps_diagnostics_for_ordinary_prose(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "Invalid input",
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed(["Please validate the requested format."])

    assert "HTTP 400" in caplog.text
    assert "code=invalid_request" in caplog.text
    assert "type=invalid_request_error" in caplog.text
    assert "reason=" not in caplog.text
    assert "Invalid input" not in caplog.text


def test_openai_embedder_status_error_log_drops_short_reason_echoed_in_input(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "bad",
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed(["bad input 7f3a9c56"])

    assert "HTTP 400" in caplog.text
    assert "reason=" not in caplog.text


def test_openai_embedder_status_error_log_drops_embedded_short_fragment(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "bad value: 123456",
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed(["secret code 123456"])

    assert "HTTP 400" in caplog.text
    assert "code=invalid_request" in caplog.text
    assert "reason=" not in caplog.text
    assert "bad value" not in caplog.text
    assert "123456" not in caplog.text


def test_openai_embedder_status_error_log_drops_short_echoed_reason(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "John",
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed(["John Smith lives at 7f3a9c56"])

    assert "HTTP 400" in caplog.text
    assert "reason=" not in caplog.text
    assert "John" not in caplog.text


def test_openai_embedder_status_error_log_drops_embedded_short_token(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "rejected alice",
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed(["notes about alice and others"])

    assert "HTTP 400" in caplog.text
    assert "reason=" not in caplog.text
    assert "rejected" not in caplog.text
    assert "alice" not in caplog.text


def test_openai_embedder_status_error_log_masks_shared_token_and_keeps_diagnostics(
    caplog,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "Invalid input",
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed(["this model is invalid"])

    assert "HTTP 400" in caplog.text
    assert "code=invalid_request" in caplog.text
    assert "type=invalid_request_error" in caplog.text
    assert "reason=" not in caplog.text
    assert "Invalid input" not in caplog.text


def test_openai_embedder_status_error_log_redacts_bare_api_key_in_provider_reason(
    caplog,
) -> None:
    leaked = "sk-proj-abcdefghijklmnop1234"

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            401,
            json={
                "error": {
                    "message": f"Incorrect API key provided: {leaked}.",
                    "type": "invalid_request_error",
                    "code": "invalid_api_key",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.AuthenticationError),
    ):
        embedder.embed([_PRIVATE_INPUT])

    assert "HTTP 401" in caplog.text
    assert "diagnosis=auth_failed" in caplog.text
    assert "code=invalid_api_key" in caplog.text
    assert "reason=" not in caplog.text
    assert "Incorrect API key" not in caplog.text
    assert leaked not in caplog.text
    assert "sk-proj" not in caplog.text


def test_openai_embedder_status_error_log_drops_credential_shaped_error_code(caplog) -> None:
    leaked = "sk-proj-abcdefghijklmnop1234"

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "invalid request",
                    "type": "invalid_request_error",
                    "code": leaked,
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed([_PRIVATE_INPUT])

    assert "HTTP 400" in caplog.text
    assert "type=invalid_request_error" in caplog.text
    assert "reason=" not in caplog.text
    assert "invalid request" not in caplog.text
    assert "code=" not in caplog.text
    assert leaked not in caplog.text
    assert "sk-proj" not in caplog.text


def test_openai_embedder_connection_error_logs_only_exception_type(caplog) -> None:
    embedder = OpenAIEmbedder(api_key="mock-key", dimension=4)
    exc = openai.APIConnectionError(
        message=f"provider unreachable: api_key=supersecret {_PRIVATE_INPUT}",
        request=httpx.Request("POST", "https://provider.example/v1/embeddings"),
    )
    mock_client = MagicMock()
    mock_client.embeddings.create = MagicMock(side_effect=exc)
    setattr(embedder, "_client", mock_client)
    setattr(embedder, "_client_fingerprint", ("mock-key", None, False, None))

    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.APIConnectionError) as error,
    ):
        embedder.embed([_PRIVATE_INPUT])

    assert error.value is exc
    assert "OpenAIEmbedder: connection error" in caplog.text
    assert "APIConnectionError" in caplog.text
    assert "provider unreachable" not in caplog.text
    assert "supersecret" not in caplog.text
    assert _PRIVATE_INPUT not in caplog.text


def test_openai_embedder_generic_api_error_logs_only_exception_type(caplog) -> None:
    embedder = OpenAIEmbedder(api_key="mock-key", dimension=4)
    exc = openai.APIError(
        f"invalid model service response: {_PRIVATE_INPUT}",
        httpx.Request("POST", "https://provider.example/v1/embeddings"),
        body=None,
    )
    mock_client = MagicMock()
    mock_client.embeddings.create = MagicMock(side_effect=exc)
    setattr(embedder, "_client", mock_client)
    setattr(embedder, "_client_fingerprint", ("mock-key", None, False, None))

    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.APIError) as error,
    ):
        embedder.embed([_PRIVATE_INPUT])

    assert error.value is exc
    assert "OpenAIEmbedder: API error — APIError" in caplog.text
    assert "invalid model service response" not in caplog.text
    assert _PRIVATE_INPUT not in caplog.text


def test_api_reranker_http_status_log_keeps_controlled_diagnostics(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert _PRIVATE_DOCUMENT.encode() in request.content
        return httpx.Response(
            429,
            json={"error": {"code": "quota_exceeded", "message": "quota exceeded"}},
        )

    reranker = _reranker_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_RERANKER_LOGGER),
        pytest.raises(BackendError) as error,
    ):
        reranker.rerank_texts("query", [_PRIVATE_DOCUMENT])

    assert error.value.__cause__ is not None
    assert type(error.value.__cause__).__name__ == "HTTPStatusError"
    assert "APIReranker(cohere): rerank request failed" in caplog.text
    assert "HTTPStatusError" in caplog.text
    assert "HTTP 429" in caplog.text
    assert "diagnosis=quota_exceeded" in caplog.text
    assert "code=quota_exceeded" in caplog.text
    assert "reason=" not in caplog.text
    assert "quota exceeded" not in caplog.text
    assert _PRIVATE_DOCUMENT not in caplog.text
    assert "private document" not in caplog.text


def test_api_reranker_http_status_log_drops_echoed_request_text(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "code": "InvalidParameter",
                "message": f"invalid input: {_PRIVATE_DOCUMENT}",
            },
        )

    reranker = _reranker_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_RERANKER_LOGGER),
        pytest.raises(BackendError),
    ):
        reranker.rerank_texts("query", [_PRIVATE_DOCUMENT])

    assert "HTTPStatusError" in caplog.text
    assert "HTTP 400" in caplog.text
    assert "code=InvalidParameter" in caplog.text
    assert "invalid input" not in caplog.text
    assert "7f3a9c" not in caplog.text
    assert _PRIVATE_DOCUMENT not in caplog.text


def test_api_reranker_http_status_log_drops_echoed_error_string_code(caplog) -> None:
    echo = "7f3a9c56"

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": echo, "message": "invalid request"})

    reranker = _reranker_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_RERANKER_LOGGER),
        pytest.raises(BackendError),
    ):
        reranker.rerank_texts("query", [f"account {echo}"])

    assert "HTTPStatusError" in caplog.text
    assert "HTTP 400" in caplog.text
    assert "reason=" not in caplog.text
    assert "invalid request" not in caplog.text
    assert echo not in caplog.text


def test_api_reranker_http_status_log_drops_echoed_chinese_fragment(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": "invalid_request",
                    "message": "invalid region: 朝阳区望京",
                }
            },
        )

    reranker = _reranker_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_RERANKER_LOGGER),
        pytest.raises(BackendError),
    ):
        reranker.rerank_texts("query", ["用户住在朝阳区望京SOHO附近"])

    assert "HTTP 400" in caplog.text
    assert "code=invalid_request" in caplog.text
    assert "reason=" not in caplog.text
    assert "朝阳区望京" not in caplog.text


def test_api_reranker_http_status_without_json_logs_status_and_type(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text=f"<html>{_PRIVATE_DOCUMENT}</html>")

    reranker = _reranker_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_RERANKER_LOGGER),
        pytest.raises(BackendError),
    ):
        reranker.rerank_texts("query", [_PRIVATE_DOCUMENT])

    assert "HTTPStatusError" in caplog.text
    assert "HTTP 502" in caplog.text
    assert "diagnosis=upstream_error" in caplog.text
    assert "<html>" not in caplog.text
    assert _PRIVATE_DOCUMENT not in caplog.text


class _FailingClient:
    @staticmethod
    def post(url, headers=None, json=None):
        del url, headers, json
        raise RuntimeError(
            f"provider rejected: quota exceeded; api_key=supersecret {_PRIVATE_DOCUMENT}"
        )


def test_api_reranker_unclassified_error_logs_only_exception_type(caplog) -> None:
    reranker = APIReranker(
        "rerank",
        "https://provider.example/v1",
        "secret",
        client=_FailingClient(),
    )

    with (
        caplog.at_level("ERROR", logger=_RERANKER_LOGGER),
        pytest.raises(BackendError),
    ):
        reranker.rerank_texts("query", [_PRIVATE_DOCUMENT])

    assert "APIReranker(cohere): rerank request failed — RuntimeError" in caplog.text
    assert "provider rejected" not in caplog.text
    assert "quota exceeded" not in caplog.text
    assert "supersecret" not in caplog.text
    assert _PRIVATE_DOCUMENT not in caplog.text


def test_openai_embedder_status_error_log_drops_short_cjk_echo(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "invalid request for 张伟明",
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed(["联系人张伟明住在北京市朝阳区望京附近"])

    assert "HTTP 400" in caplog.text
    assert "code=invalid_request" in caplog.text
    assert "reason=" not in caplog.text
    assert "张伟明" not in caplog.text


def test_openai_embedder_status_error_log_drops_quoted_credentials(caplog) -> None:
    synthetic_key = "synthetic-value-without-known-prefix"
    synthetic_token = "opaque-token-5678"

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": (
                        f'{{"api_key": "{synthetic_key}", '
                        f'"token": "{synthetic_token}"}}'
                    ),
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed([_PRIVATE_INPUT])

    assert "HTTP 400" in caplog.text
    assert "code=invalid_request" in caplog.text
    assert "reason=" not in caplog.text
    assert synthetic_key not in caplog.text
    assert synthetic_token not in caplog.text


def test_openai_embedder_status_error_log_drops_identifier_echo_with_other_separators(
    caplog,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "invalid request",
                    "type": "JohnSmith",
                    "code": "alice_smith",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed(["Alice Smith and John Smith live at 7f3a9c56"])

    assert "BadRequestError" in caplog.text
    assert "HTTP 400" in caplog.text
    assert "code=" not in caplog.text
    assert "type=" not in caplog.text
    assert "alice_smith" not in caplog.text
    assert "JohnSmith" not in caplog.text


def test_openai_embedder_generic_code_keeps_model_not_found_diagnosis(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "Model does not exist. Please check the model name.",
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed([_PRIVATE_INPUT])

    assert "diagnosis=model_not_found" in caplog.text
    assert "code=invalid_request" in caplog.text
    assert "Model does not exist" not in caplog.text
    assert _PRIVATE_INPUT not in caplog.text


def test_openai_embedder_generic_code_distinguishes_invalid_input_diagnosis(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": f"Invalid input: {_PRIVATE_INPUT}",
                    "type": "invalid_request_error",
                    "code": "invalid_request",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed([_PRIVATE_INPUT])

    assert "diagnosis=invalid_request" in caplog.text
    assert "Invalid input" not in caplog.text
    assert "7f3a9c" not in caplog.text


def test_openai_embedder_message_only_error_keeps_model_not_found_diagnosis(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "Model does not exist."}})

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed([_PRIVATE_INPUT])

    assert "diagnosis=model_not_found" in caplog.text
    assert "Model does not exist" not in caplog.text
    assert "code=" not in caplog.text
    assert "type=" not in caplog.text


def test_openai_embedder_short_request_keeps_model_not_found_diagnosis(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "Model does not exist.",
                    "type": "invalid_request_error",
                    "code": "model_not_found",
                }
            },
        )

    embedder = _embedder_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(openai.BadRequestError),
    ):
        embedder.embed(["model"])

    assert "diagnosis=model_not_found" in caplog.text
    assert "code=model_not_found" not in caplog.text
    assert "type=invalid_request_error" in caplog.text
    assert "Model does not exist" not in caplog.text


def test_api_reranker_message_only_quota_error_keeps_quota_diagnosis(caplog) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={
                "error": {
                    "message": "You exceeded your current quota, please check your billing."
                }
            },
        )

    reranker = _reranker_with_transport(respond)
    with (
        caplog.at_level("ERROR", logger=_RERANKER_LOGGER),
        pytest.raises(BackendError),
    ):
        reranker.rerank_texts("query", [_PRIVATE_DOCUMENT])

    assert "diagnosis=quota_exceeded" in caplog.text
    assert "HTTP 429" in caplog.text
    assert "exceeded your current quota" not in caplog.text
    assert _PRIVATE_DOCUMENT not in caplog.text


@pytest.mark.parametrize(
    ("status_code", "payload", "expected"),
    [
        (400, None, "invalid_request"),
        (401, None, "auth_failed"),
        (403, {"error": {"message": "forbidden"}}, "auth_failed"),
        (404, {"error": {"message": "unrecognized failure"}}, "unknown"),
        (429, {"error": {"message": "Too many requests"}}, "rate_limited"),
        (429, {"error": {"message": "You exceeded your current quota"}}, "quota_exceeded"),
        (500, {"error": {"message": "Internal server error"}}, "upstream_error"),
        (502, None, "upstream_error"),
        (
            401,
            {"error": {"code": "invalid_api_key", "message": "Incorrect API key"}},
            "auth_failed",
        ),
        (
            400,
            {"error": {"code": "invalid_request", "message": "Invalid input"}},
            "invalid_request",
        ),
    ],
)
def test_safe_outbound_error_maps_status_and_payload_to_controlled_diagnosis(
    status_code: int, payload: object | None, expected: str
) -> None:
    error = _http_status_error(status_code, payload)

    text = safe_outbound_error(error, request_texts=("hello",))

    assert f"diagnosis={expected}" in text
    assert f"HTTP {status_code}" in text


@pytest.mark.parametrize(
    ("status_code", "message", "expected"),
    [
        (502, "invalid input: account balance is low", "upstream_error"),
        (400, "unauthorized", "invalid_request"),
    ],
)
def test_safe_outbound_error_does_not_classify_echoed_message(
    status_code: int, message: str, expected: str
) -> None:
    error = _http_status_error(status_code, {"error": {"message": message}})

    text = safe_outbound_error(error, request_texts=(message,))

    assert f"diagnosis={expected}" in text
    assert message not in text
