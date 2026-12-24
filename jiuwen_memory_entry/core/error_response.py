# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared status mapping and redacted errors for HTTP and CLI."""

import os
import re
from typing import BinaryIO

from jiuwen_memory.api import AgentMemoryError, LLMServiceError, safe_error_message

_RETRY_AFTER_SECONDS = 1
_HTTP_ERROR_POLICIES = {
    "BadRequest": (400, False, None),
    "ValidationError": (400, False, None),
    "PolicyError": (400, False, None),
    "AuthenticationError": (401, False, "authentication failed"),
    "ModelDisabled": (403, False, "MODEL_DISABLED"),
    "AutoExtractionDisabled": (403, False, "AUTO_EXTRACTION_DISABLED"),
    "PermissionDeniedError": (403, False, "permission denied"),
    "NotFound": (404, False, "resource not found"),
    "NotFoundError": (404, False, "resource not found"),
    "UnknownVerb": (404, False, "resource not found"),
    "MethodNotAllowed": (405, False, "method not allowed"),
    "ConflictError": (409, False, "resource conflict"),
    "AgentImportBusyError": (409, False, "another Agent import is running"),
    "AgentImportStorageError": (
        403,
        False,
        "Local import storage cannot be verified. Check the permissions of the Windows local "
        "import directories and the SQLite database and its sidecar files, and make sure "
        "those paths are regular directories or files without links, then try again. If "
        "the error persists, restart the Local service and try again.",
    ),
    "LockTimeoutError": (400, True, "Timed out waiting for the memory write lock."),
    "RelocationInProgressError": (409, True, "memory relocation in progress"),
    "PartialFailureError": (409, False, None),
    "WriteIncompleteError": (409, False, None),
    "RateLimitedError": (429, True, "too many requests"),
    "RateLimitError": (429, True, "too many requests"),
    "LLMServiceError": (502, False, None),
    "TimeoutError": (504, False, "Media write timed out."),
    "IngestCancelled": (409, False, "Media write cancelled."),
    "LLMTimeoutError": (504, False, "Memory model request timed out."),
    "BackendError": (503, True, "service temporarily unavailable"),
    "TaskMemoryBudgetError": (422, False, "task memory read limit exceeded"),
    "HealthCheckError": (503, True, "service temporarily unavailable"),
    "SecurityUnavailable": (503, False, "HTTP authentication is not configured"),
    "PayloadTooLarge": (413, False, "request body is too large"),
    "InternalError": (500, False, "internal server error"),
    "UnsupportedStorageCapabilityError": (400, False, None),
    "StorageRetrievalError": (400, False, None),
}
_PARTIAL_FAILURE_FIELDS = ("completed", "failed", "retry_action")
_WRITE_INCOMPLETE_FIELDS = ("operation_id", "status", "refs", "retry_action")
_UNSET = object()

_START_ERROR = re.compile(
    r"((?:[A-Za-z_][A-Za-z_0-9.]{0,79})?(?:Error|Exception(?:Group)?)|pywintypes\.error)"
    r"(?::? (.*))?"
)
_OS_ERROR = re.compile(r"^\[(Errno|WinError) ([0-9]{1,5})\]")
_PIPE_ERROR = re.compile(r"^\(([0-9]{1,5}),")
_MISSING_MODULE = re.compile(r"^No module named '([A-Za-z_][A-Za-z_0-9.]{0,79})'$")


def summarize_process_stderr(tail: bytes) -> str:
    """Extract the error kind and OS code or missing module, omitting arbitrary user text."""
    for line in reversed(tail.decode(errors="replace").splitlines()):
        # A Portal worker may relay an already summarized bridge error.
        match = _START_ERROR.fullmatch(line.rpartition("stderr=")[2])
        if not match:
            continue
        kind, detail = match.groups()
        detail = detail or ""
        os_error = _OS_ERROR.match(detail)
        if os_error:
            label, code = os_error.groups()
            description = f" {os.strerror(int(code))}" if label == "Errno" else ""
            return f"{kind} [{label} {code}]{description}"
        if kind == "pywintypes.error":
            pipe_error = _PIPE_ERROR.match(detail)
            if pipe_error:
                return f"{kind} [WinError {pipe_error[1]}]"
        if kind == "ModuleNotFoundError":
            module = _MISSING_MODULE.fullmatch(detail)
            if module:
                return f"{kind}: No module named '{module[1]}'"
        return kind
    return ""


def read_process_stderr(stream: BinaryIO) -> str:
    """Summarize the last 2 KiB without loading a child's complete output."""
    stream.seek(0, os.SEEK_END)
    stream.seek(max(0, stream.tell() - 2048))
    return summarize_process_stderr(stream.read(2048))


def _error_name(value: object) -> str:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, type):
        return value.__name__
    return type(value).__name__


def error_response(error: object, detail: object = "") -> tuple[int, dict[str, object], int | None]:
    """Translate an internal error name into the stable HTTP error envelope."""
    name = _error_name(error)
    policy = _HTTP_ERROR_POLICIES.get(name)
    if policy is None:
        if isinstance(error, AgentMemoryError) or (
            isinstance(error, type) and issubclass(error, AgentMemoryError)
        ):
            status, retryable, fixed_message = 400, False, None
        else:
            name = "InternalError"
            status, retryable, fixed_message = _HTTP_ERROR_POLICIES[name]
    else:
        status, retryable, fixed_message = policy
    model_error = detail if isinstance(detail, LLMServiceError) else error
    retryable = model_error.retryable if isinstance(model_error, LLMServiceError) else retryable
    if fixed_message is None:
        message = safe_error_message(Exception(str(detail)))
    else:
        message = fixed_message
    body: dict[str, object] = {
        "error": name or "InternalError",
        "message": message,
        "retryable": retryable,
    }
    if name in ("ModelDisabled", "AutoExtractionDisabled"):
        body["error"] = message
    if name == "PartialFailureError":
        for field in _PARTIAL_FAILURE_FIELDS:
            value = getattr(detail, field, _UNSET)
            if value is not _UNSET:
                body[field] = value
    elif name == "WriteIncompleteError":
        for field in _WRITE_INCOMPLETE_FIELDS:
            value = getattr(detail, field, _UNSET)
            if value is not _UNSET:
                body[field] = value
    outcome = detail if hasattr(detail, "partial_write") else error
    for field in ("unit_ids", "partial_write", "retry_requires_reconciliation"):
        value = getattr(outcome, field, _UNSET)
        if value is not _UNSET:
            body[field] = value
    retry_after = _RETRY_AFTER_SECONDS if retryable and status == 429 else None
    return status, body, retry_after
