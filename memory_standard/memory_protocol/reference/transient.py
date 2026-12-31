from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any


class TransientStore:
    """Small no_persist buffer used by the example client.

    It stores content only for the lifetime of one in-flight application call
    and records metadata-only cleanup evidence.  A monotonic clock gives the
    max_transient_seconds boundary; callers also clean on delivery, failure,
    cancellation, disconnect, exit and revocation.
    """

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        max_transient_seconds: int = 120,
    ) -> None:
        self._monotonic = monotonic
        self.max_transient_seconds = max_transient_seconds
        self._content: dict[str, str] = {}
        self._deadlines: dict[str, float] = {}
        self.events: list[dict[str, Any]] = []

    def retain(self, memories: list[dict[str, Any]]) -> list[str]:
        self.expire()
        retained: list[str] = []
        now = self._monotonic()
        for memory in memories:
            if "no_persist" not in memory.get("use_constraints", []):
                continue
            memory_id = str(memory.get("id", ""))
            self._content[memory_id] = str(memory.get("content", ""))
            # Re-delivery, retry or a new session must not extend the original
            # earliest termination boundary for the same retention id.
            self._deadlines.setdefault(
                memory_id, now + self.max_transient_seconds
            )
            retained.append(memory_id)
        if retained:
            self.events.append(
                {
                    "event": "retain",
                    "ids": retained,
                    "expires_monotonic_ms": round(
                        min(self._deadlines[memory_id] for memory_id in retained)
                        * 1000,
                        3,
                    ),
                    "deadlines_monotonic_ms": {
                        memory_id: round(self._deadlines[memory_id] * 1000, 3)
                        for memory_id in retained
                    },
                }
            )
        return retained

    def expire(self) -> list[str]:
        now = self._monotonic()
        expired = [
            memory_id
            for memory_id, deadline in self._deadlines.items()
            if now >= deadline
        ]
        if expired:
            self._scrub(expired, "max_transient_seconds")
        return expired

    def cleanup(self, reason: str) -> list[str]:
        self.expire()
        ids = list(self._content)
        if ids:
            self._scrub(ids, reason)
        return ids

    def _scrub(self, ids: list[str], reason: str) -> None:
        for memory_id in ids:
            self._content[memory_id] = "[SCRUBBED]"
            self._content.pop(memory_id, None)
            self._deadlines.pop(memory_id, None)
        self.events.append(
            {
                "event": "cleanup",
                "ids": list(ids),
                "reason": reason,
                "at_monotonic_ms": round(self._monotonic() * 1000, 3),
            }
        )

    @property
    def retained_ids(self) -> list[str]:
        return sorted(self._content)

    def snapshot(self) -> dict[str, Any]:
        return {
            "retained_ids": self.retained_ids,
            "events": list(self.events),
            "max_transient_seconds": self.max_transient_seconds,
        }


__all__ = ["TransientStore"]
