"""出站模型调用错误日志保留脱敏后的 provider 原因。"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import httpx
import openai
import pytest

from jiuwen_memory.common.embedder.embedder_impl.openai_embedder import OpenAIEmbedder
from jiuwen_memory.common.errors import BackendError
from jiuwen_memory.common.reranker.reranker_impl.api_reranker import APIReranker

pytestmark = pytest.mark.unit

_EMBEDDER_LOGGER = "agent_memory.common.embedder.embedder_impl.openai_embedder"
_RERANKER_LOGGER = "agent_memory.common.reranker.reranker_impl.api_reranker"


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


@pytest.mark.parametrize(
    ("error_factory", "expected_label", "expected_reason"),
    [
        (
            lambda request: openai.APIConnectionError(
                message="provider unreachable: api_key=supersecret",
                request=request,
            ),
            "connection error",
            "provider unreachable",
        ),
        (
            lambda request: openai.BadRequestError(
                "Error code: 400 - Model does not exist. api_key=supersecret",
                response=httpx.Response(400, request=request),
                body=None,
            ),
            "API error",
            "Error code: 400 - Model does not exist.",
        ),
    ],
    ids=["connection", "api-status"],
)
def test_openai_embedder_error_log_keeps_redacted_provider_reason(
    caplog, error_factory, expected_label: str, expected_reason: str
) -> None:
    embedder = OpenAIEmbedder(api_key="mock-key", dimension=4)
    exc = error_factory(httpx.Request("POST", "https://provider.example/v1/embeddings"))
    mock_client = MagicMock()
    mock_client.embeddings.create = MagicMock(side_effect=exc)
    setattr(embedder, "_client", mock_client)
    setattr(embedder, "_client_fingerprint", ("mock-key", None, False, None))

    with (
        caplog.at_level("ERROR", logger=_EMBEDDER_LOGGER),
        pytest.raises(type(exc)) as error,
    ):
        embedder.embed(["private input"])

    assert error.value is exc
    assert "OpenAIEmbedder:" in caplog.text
    assert expected_label in caplog.text
    assert expected_reason in caplog.text
    assert "api_key=<redacted>" in caplog.text
    assert "supersecret" not in caplog.text
    assert "private input" not in caplog.text


class _FailingClient:
    def post(self, url, headers=None, json=None):
        del url, headers, json
        raise RuntimeError("provider rejected: quota exceeded; api_key=supersecret")


def test_api_reranker_error_log_keeps_redacted_provider_reason(caplog) -> None:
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
        reranker.rerank_texts("query", ["private document"])

    assert "APIReranker(cohere): rerank request failed" in caplog.text
    assert "provider rejected: quota exceeded" in caplog.text
    assert "api_key=<redacted>" in caplog.text
    assert "supersecret" not in caplog.text
