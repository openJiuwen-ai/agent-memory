"""Session-local references. Only a trusted final executor can consume a grant."""

import base64
import hmac
import secrets
import threading
import time
from dataclasses import asdict, dataclass

from ._validation import has_exact_type
from .detectors.regex import CREDENTIAL_REF, PRIVACY_TOKEN
from .hooks import Hook
from .runtime import (
    Actor,
    ApprovalChoice,
    Operation,
    PayloadInspection,
    SecurityDenied,
    encode_payload,
)


class CredentialDispatcher:
    """One-use plans are issued and consumed synchronously on the Worker event loop."""

    def __init__(self):
        self._plans = {}

    def claim(self, ticket, security):
        identity, plan = self._plans.pop(ticket)
        if security is not identity:
            raise SecurityDenied("凭据请求身份不一致")
        return plan

    async def execute(self, api, security, plan):
        ticket = secrets.token_urlsafe(32)
        self._plans[ticket] = security, plan
        try:
            await api.use_credential(ticket, security=security)
        except Exception:
            raise SecurityDenied("凭据使用未完成") from None
        finally:
            self._plans.pop(ticket, None)


@dataclass(frozen=True)
class _Fragment:
    owner: Actor
    unit_id: str
    revision: str
    slot: int


class CredentialSession:
    """References name fragments, never destinations. Each send needs a fresh grant."""

    def __init__(
        self, plugin, *, scope, api, authenticate, dispatcher, provider, revision, authorize,
    ):
        self.plugin, self.scope, self.api = plugin, scope, api
        self._authenticate, self._dispatcher = authenticate, dispatcher
        self._provider, self._revision = provider, revision
        self._authorize = authorize
        self._closed = False
        self._key = secrets.token_bytes(32)
        self._aliases = {}
        self._lock = threading.Lock()

    def _allowed(self, actor, hook):
        return (
            not self._closed and not self.plugin.closed
            and (actor.tenant_id, actor.user_id) == (self.scope.org, self.scope.user)
            and self._authorize(actor, hook) is True
        )

    def _issue(self, fragment):
        with self._lock:
            if self._closed:
                raise SecurityDenied("凭据会话已关闭")
            now = time.monotonic()
            self._aliases = {k: v for k, v in self._aliases.items() if v[1] > now}
            for alias, (current, _) in self._aliases.items():
                if current == fragment:
                    return alias
            if len(self._aliases) >= 1024:
                raise SecurityDenied("会话凭据引用已达上限")
            data = encode_payload([
                "v1", self._provider, asdict(self.scope), asdict(fragment), secrets.token_hex(16),
            ])
            digest = hmac.digest(self._key, data.encode(), "sha256")[:24]
            alias = "[JW-CRED:v1:" + base64.urlsafe_b64encode(digest).decode() + "]"
            self._aliases[alias] = fragment, now + 600
            return alias

    def view(self, actor, unit):
        if unit.scope != self.scope or unit.system_metadata.get("privacy_level") != "S3":
            return {}
        if (
            not self._allowed(actor, Hook.BEFORE_MEMORY_EXPORT)
            or self.plugin.owner_for(actor) != actor
        ):
            return {}
        revision = unit.system_metadata["privacy_revision"]
        slots = self.api.credential_slots(
            unit.id, unit.scope, revision=revision, security=self._authenticate(),
        )
        tokens = [m.group() for m in PRIVACY_TOKEN.finditer(unit.content)]
        return {
            tokens[index]: self._issue(_Fragment(actor, unit.id, revision, index))
            for index in slots
        }

    def validate(self, actor, reference, hook):
        denied = "凭据引用已过期、来源不一致或用途未授权"
        if not has_exact_type(reference, str) or not CREDENTIAL_REF.fullmatch(reference):
            raise SecurityDenied(denied)
        with self._lock:
            fragment, expires = self._aliases.get(reference, (None, 0))
        if not fragment or time.monotonic() >= expires:
            raise SecurityDenied(denied)
        if (
            hook not in (Hook.BEFORE_LLM_CALL, Hook.BEFORE_TOOL_CALL)
            or not self._allowed(actor, hook) or self.plugin.owner_for(actor) != fragment.owner
        ):
            raise SecurityDenied(denied)
        snapshot = self.plugin.sources.snapshot(actor)
        scope = self.scope
        coordinates = (scope.org, scope.space, scope.user, scope.agent, scope.session)
        if not any(
            ref.provider == self._provider and ref.scope == coordinates
            and ref.unit_id == fragment.unit_id and ref.revision == fragment.revision
            and ref.level == "S3" for ref in snapshot.references
        ):
            raise SecurityDenied(denied)
        return fragment, snapshot.version

    async def execute(self, actor, reference, hook, *, target, action, fingerprint, dispatch):
        from jiuwen_memory.api import CredentialUse

        fragment, version = self.validate(actor, reference, hook)
        digest = fingerprint()

        def recheck():
            current = self.validate(actor, reference, hook)
            if current != (fragment, version) or fingerprint() != digest:
                raise SecurityDenied("凭据目标、字段或调用已改变")

        operation = Operation.create(
            actor=actor, hook=hook, operation_id=secrets.token_hex(16),
            target=target, action=action, source_level="S3", source_version=version,
            payload={"fragment": asdict(fragment), "digest": digest},
        )
        revision = self._revision
        broker = self.plugin.broker
        request = broker.prepare(
            operation, PayloadInspection("S3", None),
            (ApprovalChoice.CONTINUE_ORIGINAL, ApprovalChoice.ABORT), revision, credential=True,
        )
        try:
            self.plugin.inbox.present(request.public(), actor=actor)
            await broker.wait(request.approval_id)
            async with self.plugin.sources.alease(actor, version):
                recheck()
                broker.claim(request.approval_id, operation, revision)

                async def deliver(secret, account):
                    recheck()
                    if account is not None:
                        raise SecurityDenied("凭据字段不一致")
                    await dispatch(secret)

                plan = CredentialUse(
                    self.scope, fragment.unit_id, fragment.revision, fragment.slot, None, deliver,
                )
                await self._dispatcher.execute(self.api, self._authenticate(), plan)
        finally:
            broker.cancel(request.approval_id)

    async def aclose(self):
        with self._lock:
            self._closed = True
            self._aliases.clear()
