# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared mapping preserves rate limits and redacts provider details."""

import pytest

from jiuwen_memory.api import LLMServiceError, LLMTimeoutError, LockTimeoutError, RateLimitedError
from jiuwen_memory_entry.core.error_response import error_response
from jiuwen_memory_entry.local.http_agents import AgentImportStorageError
from tests.unit.jiuwen_memory_entry.fixtures import upstream_api_error

pytestmark = pytest.mark.unit


def test_agent_import_storage_error_explains_retry_and_restart() -> None:
    status, body, retry_after = error_response(AgentImportStorageError())

    assert status == 403
    assert retry_after is None
    assert body["error"] == "AgentImportStorageError"
    assert "Local import storage cannot be verified" in body["message"]
    assert (
        "local import directories and the SQLite database and its sidecar files"
        in body["message"]
    )
    assert "regular directories or files without links" in body["message"]
    assert "then try again" in body["message"]
    assert "restart the Local service and try again" in body["message"]


@pytest.mark.parametrize("kind", ["sdk", "domain"])
@pytest.mark.parametrize("form", ["instance", "class", "name"])
def test_rate_limit_response(kind: str, form: str) -> None:
    error = upstream_api_error() if kind == "sdk" else RateLimitedError("private-detail")
    value = {"instance": error, "class": type(error), "name": type(error).__name__}[form]
    assert error_response(value, error) == (
        429,
        {"error": type(error).__name__, "message": "too many requests", "retryable": True},
        1,
    )


@pytest.mark.parametrize("status", [400, 500])
def test_other_sdk_errors_remain_internal(status: int) -> None:
    error = upstream_api_error(status)
    assert error_response(error, error) == (
        500,
        {"error": "InternalError", "message": "internal server error", "retryable": False},
        None,
    )


def test_write_incomplete_maps_to_409_with_recovery_fields() -> None:
    from jiuwen_memory.api import WriteIncompleteError

    error = WriteIncompleteError(
        operation_id="evt-7",
        status="unknown",
        retry_action="recover_then_retry",
        refs=(),
    )
    status, body, retry_after = error_response(error.__class__, error)
    assert status == 409
    assert retry_after is None
    assert body["error"] == "WriteIncompleteError"
    assert body["retryable"] is False
    assert body["operation_id"] == "evt-7"
    assert body["status"] == "unknown"
    assert body["retry_action"] == "recover_then_retry"
    assert body["refs"] == ()


@pytest.mark.parametrize("form", ["instance", "class", "name"])
@pytest.mark.parametrize("upstream, retryable", [
    (401, False), (403, False), (404, False), (408, True), (409, True),
    (429, True), (503, True), (None, True),
])
def test_model_error_retryability_matches_domain(upstream, retryable, form):
    error = LLMServiceError(upstream)
    value = {"instance": error, "class": type(error), "name": type(error).__name__}[form]
    status, body, _ = error_response(value, error)
    assert status == 502
    assert body["retryable"] is retryable
    assert body["retryable"] is error.retryable


def test_model_timeout_remains_non_retryable():
    status, body, _ = error_response(LLMTimeoutError, LLMTimeoutError("private timeout"))
    assert status == 504 and not body["retryable"]
    assert body["message"] == "Memory model request timed out."


@pytest.mark.parametrize("form", ["instance", "class", "name"])
def test_lock_timeout_is_retryable_without_exposing_lock_coordinates(form):
    error = LockTimeoutError("am:lock:v1:private-org:private-space:private-user:_:_:infer_write")
    value = {"instance": error, "class": type(error), "name": type(error).__name__}[form]

    assert error_response(value, error) == (
        400,
        {"error": "LockTimeoutError", "message": "Timed out waiting for the memory write lock.", "retryable": True},
        None,
    )
