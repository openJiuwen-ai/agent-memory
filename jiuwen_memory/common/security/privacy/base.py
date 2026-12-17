"""Privacy protection contracts; optional and independent of the primary authenticator."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from functools import wraps
from inspect import iscoroutinefunction
from typing import Any, Protocol, runtime_checkable

from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.text_split import split_within_limit
from jiuwen_memory.common.type_def import MemoryUnit, RawPayload, Scope

PRIVACY_TOKEN = re.compile(r"\[JW-PRIVATE:([a-f0-9]{48})\]")
_TOKEN_WIDTH = len("[JW-PRIVATE:") + 48 + 1


def protected_text_boundary(text: str, position: int, *, right: bool = False) -> int:
    """Keep an opaque reference whole; this pure operation grants no access to its value."""
    for match in PRIVACY_TOKEN.finditer(
        text, max(0, position - _TOKEN_WIDTH), min(len(text), position + _TOKEN_WIDTH)
    ):
        if match.start() < position < match.end():
            return match.end() if right else match.start()
    return position


def split_protected_text(text: str, limit: int) -> list[str]:
    """Use the shared paragraph splitter without bisecting opaque references."""
    from jiuwen_memory.common.errors import ValidationError

    def boundary(remaining: str, cut: int) -> int:
        cut = protected_text_boundary(remaining, cut)
        if cut == 0:
            raise ValidationError("privacy placeholder exceeds configured text limit")
        return cut

    return split_within_limit(text, limit, boundary=boundary)


class PrivacyProducer(Factory):
    TOP_NAME = "privacy"


@dataclass(frozen=True)
class HumanViewContent:
    """Terminal human response; never a MemoryUnit or retrieval result."""

    unit_id: str
    content: str = field(repr=False)


@runtime_checkable
class HumanViewRenderer(Protocol):
    async def render_human_view(
        self, privacy: PrivacyProtection, operation: str, current: MemoryUnit
    ) -> HumanViewContent:
        """Return a one-use human result after the caller's proof and resource PEP."""


class PrivacyProtection(ABC):
    @abstractmethod
    def stage_disclosure(self, unit: MemoryUnit) -> str:
        """Retain a bounded protected snapshot; return a server-only operation handle."""

    @abstractmethod
    def cancel_disclosure(self, operation: str) -> None:
        """Discard a pending protected snapshot without decrypting it."""

    @abstractmethod
    def render_disclosure(self, operation: str, current: MemoryUnit) -> HumanViewContent:
        """Consume a snapshot after human proof/PEP; require its current version and content."""

    @abstractmethod
    def staging_scope(self, *, retain_on_success: bool = False) -> AbstractContextManager[None]:
        """Own new volatile ciphertext; release it when a write/processing scope finishes."""

    def bind_audit(self, audit) -> None:
        """Bind the final shared AuditLogger, including its optional integrity wrapper."""

    def health(self) -> None:
        """Check the vault and cryptography dependency."""

    def preview_echo(self, value: Any, *, label: str = "") -> Any:
        """Sanitize a caller-input echo, including invalid placeholder attempts."""
        if isinstance(value, str):
            return self.preview(value.replace("[JW-PRIVATE:", "[PRIVATE:"), label=label)
        if isinstance(value, list):
            return [self.preview_echo(item, label=label) for item in value]
        if isinstance(value, dict):
            return {
                self.preview_echo(key): self.preview_echo(item, label=str(key))
                for key, item in value.items()
            }
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            protected = self.preview(str(value), label=label)
            return protected if protected != str(value) else value
        return value

    @abstractmethod
    def inherit_classification(
        self,
        unit: MemoryUnit | RawPayload,
        sources: list[MemoryUnit | RawPayload],
    ) -> None:
        """Retain the strongest original classification when processing removes evidence."""

    @abstractmethod
    def preview(self, text: str, *, label: str = "") -> str:
        """Mask untrusted routing/query text without retaining originals."""

    @abstractmethod
    def ingress(self, payload: RawPayload) -> RawPayload:
        """Validate and classify a copy; trusted processing retains its original content."""

    @abstractmethod
    def split_input(self, text: str, limit: int) -> list[str]:
        """Split original processing input without bisecting a detected sensitive span."""

    def credential_slots(self, unit: MemoryUnit) -> tuple[int, ...]:
        """Return verified indices only, never raw values."""
        return ()

    def credential_fields(
        self, unit: MemoryUnit, slot: int, account_slot: int | None,
    ) -> tuple[str, str | None]:
        """Only for the runtime's trusted single-use executor."""
        raise NotImplementedError("provider does not support credential use")

    def render_agent(
        self, unit: MemoryUnit, levels: frozenset[str], *,
        protect_credentials: bool = False,
    ) -> str:
        """Optional, restricted to authenticated MemoryAPI reads."""
        raise NotImplementedError("provider does not support agent disclosure")

    @abstractmethod
    def prepare(self, unit: MemoryUnit) -> None:
        """Protect supported projections at the persistence boundary, before stored indexing."""

    @abstractmethod
    def relocate(self, unit: MemoryUnit, target: Scope) -> None:
        """Stage ciphertext references after a trusted router has validated the target."""

    @abstractmethod
    def validate_existing(self, unit: MemoryUnit, *, channel: str = "memory") -> None:
        """Refuse a legacy/unmigrated namespace before the runtime is published."""

    @abstractmethod
    def persist(self, unit: MemoryUnit, *, channel: str = "memory") -> None:
        """Persist encrypted fragments and a scope/version/content-bound manifest."""

    @abstractmethod
    def write(
        self,
        unit: MemoryUnit,
        commit: Callable[[MemoryUnit], None],
        read: Callable[[], MemoryUnit | None],
        *,
        channel: str = "memory",
    ) -> None:
        """Publish protected truth; reconcile failures without destroying surviving revisions."""

    def write_batch(
        self,
        units: list[MemoryUnit],
        commit: Callable[[], None],
        read: Callable[[MemoryUnit], MemoryUnit | None],
    ) -> None:
        """Publish one batch of protected units with a single truth commit."""
        from jiuwen_memory.common.errors import ValidationError

        # Preserve the bounded callback protocol for existing providers.
        if len(units) > 64:
            raise ValidationError("This privacy provider supports up to 64 units per write batch")

        def stage(index: int) -> None:
            if index == len(units):
                commit()
                return
            unit = units[index]
            self.write(unit, lambda _: stage(index + 1), lambda: read(unit))

        stage(0)

    @abstractmethod
    def refresh_revision(self, unit: MemoryUnit) -> None:
        """Copy a matching committed manifest revision to the caller's protected unit."""

    @abstractmethod
    def discard(
        self,
        scope: Scope,
        unit_ids: list[str],
        *,
        channel: str = "memory",
        commit: Callable[[], None] | None = None,
    ) -> None:
        """Delete truth first when supplied, then revoke its private state under the same lock."""

    @abstractmethod
    def discard_scope(self, scope: Scope) -> None:
        """Hard-delete private records under the selected complete or prefix Scope."""

    @abstractmethod
    def render(self, unit: MemoryUnit) -> str:
        """Private service operation, callable only after human proof and normal resource PEP."""


def privacy_enabled(config: Any) -> bool:
    """Read the deployment's fixed privacy switch without constructing its provider."""
    default = bool(config.ctx.namespaces.get(PrivacyProducer.TOP_NAME))
    enabled = config.ctx.globals.get("privacy_enabled", default)
    from jiuwen_memory.common.errors import ValidationError

    if not isinstance(enabled, bool):
        raise ValidationError("globals.privacy_enabled must be bool")
    return enabled


def optional_privacy(config: Any) -> PrivacyProtection | None:
    from jiuwen_memory.common.errors import ValidationError

    if not privacy_enabled(config):
        return None
    specs = config.ctx.namespaces.get(PrivacyProducer.TOP_NAME, {})
    if not specs:
        raise ValidationError("privacy_enabled requires privacy.default configuration")

    if set(specs) != {"default"} or specs["default"].new_instance:
        raise ValidationError("privacy requires one shared instance named default")
    return PrivacyProducer.build_named("default", config.ctx)


def privacy_operation(method: Callable[..., Any]) -> Callable[..., Any]:
    """Preserve public signatures while bounding volatile staging to one complete operation."""

    def scope(owner):
        privacy = getattr(owner, "_privacy", None)
        return privacy.staging_scope() if privacy is not None else nullcontext()

    if iscoroutinefunction(method):

        @wraps(method)
        async def asynchronous(self, *args, **kwargs):
            with scope(self):
                return await method(self, *args, **kwargs)

        return asynchronous

    @wraps(method)
    def synchronous(self, *args, **kwargs):
        with scope(self):
            return method(self, *args, **kwargs)

    return synchronous
