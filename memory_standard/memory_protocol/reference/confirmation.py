from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


class ConfirmationConflictError(ValueError):
    reason = "invalid_params"


@dataclass
class PendingConfirmation:
    token: str
    scope: tuple[str, str]
    request_digest: str
    deadline: float
    state: str = "in_progress"
    prompt_count: int = 1
    fields: dict[str, Any] = field(default_factory=dict)


class ConfirmationCoordinator:
    """One-time confirmation lifecycle for Pending/in-progress requests.

    The reference Host's synchronous provider path does not use this queue;
    this class records the exact pending/retry/timeout/revoke state machine for
    a host or test adapter that needs to defer user confirmation.
    """

    def __init__(
        self,
        *,
        timeout_seconds: int = 60,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self._monotonic = monotonic
        self._pending: dict[tuple[str, str], PendingConfirmation] = {}
        self._tokens: dict[str, PendingConfirmation] = {}
        self._commits: set[str] = set()

    def begin(
        self, *, client_id: str, idempotency_key: str, request_digest: str
    ) -> PendingConfirmation:
        scope = (client_id, idempotency_key)
        self._expire(scope)
        existing = self._pending.get(scope)
        if existing is not None:
            if existing.request_digest != request_digest:
                raise ConfirmationConflictError(
                    "same idempotency key with a different confirmation request"
                )
            # A retry with the same still-pending key must not reprompt.
            return existing
        pending = PendingConfirmation(
            token=secrets.token_urlsafe(16),
            scope=scope,
            request_digest=request_digest,
            deadline=self._monotonic() + self.timeout_seconds,
        )
        self._pending[scope] = pending
        self._tokens[pending.token] = pending
        return pending

    def _expire(self, scope: tuple[str, str]) -> None:
        pending = self._pending.get(scope)
        if (
            pending is not None
            and pending.state == "in_progress"
            and self._monotonic() >= pending.deadline
        ):
            pending.state = "timed_out"

    def query(self, *, client_id: str, idempotency_key: str) -> str:
        scope = (client_id, idempotency_key)
        self._expire(scope)
        pending = self._pending.get(scope)
        return pending.state if pending is not None else "unknown"

    def pending_for(
        self, *, client_id: str, idempotency_key: str
    ) -> PendingConfirmation | None:
        return self._pending.get((client_id, idempotency_key))

    def retry(self, *, client_id: str, idempotency_key: str) -> dict[str, Any]:
        scope = (client_id, idempotency_key)
        self._expire(scope)
        pending = self._pending.get(scope)
        if pending is None:
            return {"state": "unknown", "in_progress": False}
        return {
            "state": pending.state,
            "in_progress": pending.state == "in_progress",
            "prompt_count": pending.prompt_count,
        }

    def decide(self, token: str, *, approved: bool) -> str:
        pending = self._tokens.get(token)
        if pending is None:
            return "unknown"
        self._expire(pending.scope)
        if pending.state != "in_progress":
            return pending.state
        pending.state = "approved" if approved else "denied"
        return pending.state

    def revoke(self, *, client_id: str) -> list[str]:
        revoked = []
        for pending in self._pending.values():
            if pending.scope[0] != client_id:
                continue
            if pending.state in {"in_progress", "approved"}:
                pending.state = "revoked"
                revoked.append(pending.token)
        return revoked

    def consume_commit(self, token: str) -> bool:
        """A one-time permit; retrying/replaying after commit must not resubmit."""
        pending = self._tokens.get(token)
        if pending is None or pending.state != "approved":
            return False
        if token in self._commits:
            return False
        self._commits.add(token)
        pending.state = "committed"
        return True


__all__ = [
    "ConfirmationConflictError",
    "ConfirmationCoordinator",
    "PendingConfirmation",
]
