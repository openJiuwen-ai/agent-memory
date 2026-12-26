# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public failure codes for video resources. Never expose a job diagnostic as UI text."""

import subprocess

import httpx

from jiuwen_memory.common.errors import BackendError, LLMTimeoutError

_MODEL_REASONS = {"auth", "limit", "timeout", "endpoint", "request", "response", "failed"}
_VIDEO_ERRORS = {
    "video_media_tools", "video_media_failed", "video_clip_too_large", "video_embedding_required",
    *(
        f"video_{stage}_{reason}"
        for stage in ("vision", "asr", "main")
        for reason in _MODEL_REASONS
    ),
}


class VideoFailure(BackendError):
    """A video pipeline failure whose message is a stable, non-sensitive code."""


def public_video_error(error: str) -> str:
    if error == "configure an Embedding model before adding video memories":
        return "video_embedding_required"
    return error if isinstance(error, str) and error in _VIDEO_ERRORS else "video_processing_failed"


def model_failure(stage: str, exc: Exception) -> VideoFailure:
    """Classify structured upstream failures before the job flattens them to a string."""
    reason = "response" if isinstance(exc, ValueError) else "failed"
    cause = exc
    for _ in range(5):
        if isinstance(cause, (TimeoutError, LLMTimeoutError, httpx.TimeoutException)):
            reason = "timeout"
            break
        status = getattr(cause, "upstream_status", None) or getattr(cause, "status_code", None)
        if status is None:
            status = getattr(getattr(cause, "response", None), "status_code", None)
        if isinstance(status, int):
            reason = {
                400: "request", 401: "auth", 403: "auth", 404: "endpoint",
                408: "timeout", 429: "limit", 504: "timeout",
            }.get(status, "failed")
            break
        if isinstance(cause, subprocess.SubprocessError):
            return VideoFailure("video_media_failed")
        if cause.__cause__ is None:
            break
        cause = cause.__cause__
    return VideoFailure(f"video_{stage}_{reason}")
