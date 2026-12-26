# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve the opt-in JiuwenSwarm EE Work search limit at the HTTP boundary."""

import logging
import re
from dataclasses import dataclass
from http.client import HTTPMessage

from jiuwen_memory.api import ValidationError
from jiuwen_memory_adapter.jiuwenswarm.recall_contract import (
    MAX_TOP_K,
    RECALL_POLICY_HEADER,
    WORK_PREFETCH_FALLBACK_TOP_K,
    WORK_PREFETCH_POLICY,
)

logger = logging.getLogger("agent_memory.http.recall_policy")
_SETTING = "http.jiuwenswarm.work.prefetch_top_k"


@dataclass(frozen=True)
class WorkPrefetchPolicy:
    """A single validated policy for the lifetime of an EE listener."""

    top_k: int = WORK_PREFETCH_FALLBACK_TOP_K
    source: str = "builtin_default"

    @classmethod
    def from_http_settings(cls, http: dict) -> "WorkPrefetchPolicy":
        if not isinstance(http, dict):
            raise ValidationError("http configuration must be an object")
        swarm = http.get("jiuwenswarm", {})
        if not isinstance(swarm, dict) or swarm.keys() - {"work"}:
            raise ValidationError("http.jiuwenswarm must be an object with only a work section")
        work = swarm.get("work", {})
        if not isinstance(work, dict) or work.keys() - {"prefetch_top_k"}:
            raise ValidationError(
                "http.jiuwenswarm.work must be an object with only prefetch_top_k"
            )
        if "prefetch_top_k" not in work:
            return cls()
        value = work["prefetch_top_k"]
        # load_layer expands environment variables after parsing the YAML.
        if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]?", value):
            value = int(value)
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= MAX_TOP_K:
            raise ValidationError(f"{_SETTING} must be an integer between 1 and {MAX_TOP_K}")
        return cls(value, "yaml")

    @staticmethod
    def matches(headers: HTTPMessage | None, payload: object) -> bool:
        """Require a unique v1 marker and the exact legacy fallback, never infer intent."""
        if headers is None:
            return False
        # HTTPMessage.items() preserves duplicates. Also reject coalesced headers.
        values = [
            value for key, value in headers.items()
            if key.lower() == RECALL_POLICY_HEADER.lower()
        ]
        if values != [WORK_PREFETCH_POLICY]:
            return False
        limit = payload.get("top_k") if isinstance(payload, dict) else None
        if (
            not isinstance(limit, int) or isinstance(limit, bool)
            or limit != WORK_PREFETCH_FALLBACK_TOP_K
        ):
            logger.warning("Ignoring Work prefetch policy with incompatible top_k")
            return False
        return True
