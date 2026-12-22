# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""verify_audit 的 surface 暴露边界与 PEP 契约（PR3 接口文档 §6.1）。

用 stub provider 验证 PEP 层契约（密码学与链式语义在 provider/store 专项测试覆盖）；
真实认证接入前 generic dispatch 不注册该管理面 verb，避免把 payload actor 当成可信
根身份。
"""

from __future__ import annotations

import importlib
import inspect
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from jiuwen_memory.api.memory_api_impl.assembly import _build_kernel as build_kernel
from jiuwen_memory.api.memory_api_impl.local_memory_api import LocalMemoryAPI
from jiuwen_memory.common.errors import RateLimitedError, ValidationError
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.security.basic_sec.authorization.base import (
    AuthorizationDecision,
    Authorizer,
)
from jiuwen_memory.common.security.basic_sec.types import Action
from jiuwen_memory.common.security.storage_sec.audit_integrity.base import (
    AnchorState,
    AuditIntegrityError,
    AuditIntegrityProvider,
    AuditIntegrityStatus,
    AuditVerificationLimits,
    AuditVerificationResult,
    Proof,
)
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.config import Config
from jiuwen_memory_entry.core.legacy_request_adapter import build_legacy_dispatch_request
from tests.support.scoped_authenticator import ScopedAuthenticator

pytestmark = pytest.mark.unit

_BOOTSTRAP = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
    "jiuwen_memory_entry",
    "core",
)
if _BOOTSTRAP not in sys.path:
    sys.path.append(_BOOTSTRAP)

handler = importlib.import_module("handler")


def _clean_result() -> AuditVerificationResult:
    return AuditVerificationResult(
        status=AuditIntegrityStatus.CLEAN,
        checked_count=5,
        error_count=0,
        truncated=False,
        high_water_mark=5,
        key_epoch_range=(1, 1),
        anchor=AnchorState(checked=False),
    )


def _srv(api) -> object:
    class _Srv:
        def __init__(self, api_obj) -> None:
            self.api = api_obj

    return _Srv(api)


def test_generic_dispatch_does_not_expose_verify_audit_before_real_authentication() -> None:
    """payload actor 不能构造根权限；真实认证接入前管理面 verb 不注册。"""

    class _Api:
        called = False

        def verify_audit(self, **kwargs):
            self.called = True
            return _clean_result()

    api = _Api()
    status, body = handler.dispatch(
        _srv(api),
        build_legacy_dispatch_request(
            "verify_audit",
            {"actor_user": "root"},
            security=internal_context(ScopedAuthenticator(Scope(org="system", user="auditor"))),
        ),
    )

    assert status == 404
    assert body["error"] == "UnknownVerb"
    assert api.called is False


# -- LocalMemoryAPI（PEP）契约 -------------------------------------------- #


class _StubProvider(AuditIntegrityProvider):
    def __init__(
        self,
        result: AuditVerificationResult | None = None,
        error: Exception | None = None,
        calls: list[str] | None = None,
    ) -> None:
        self.result = result or _clean_result()
        self.error = error
        self.calls = calls
        self.verify_kwargs = None

    def chain_store(self):
        return self

    def capabilities(self):
        raise NotImplementedError

    def record_chained(self, event):
        raise NotImplementedError

    def verify(self, **kwargs) -> AuditVerificationResult:
        if self.calls is not None:
            self.calls.append("provider.verify")
        self.verify_kwargs = kwargs
        if self.error is not None:
            raise self.error
        return self.result

    def active_key_ref(self):
        raise NotImplementedError

    def health(self) -> None:
        return None


class _StubGuard:
    def __init__(self, *, capacity: int = 1) -> None:
        self._capacity = capacity
        self.acquired = 0
        self.released = 0

    def acquire(self) -> bool:
        if self.acquired - self.released >= self._capacity:
            return False
        self.acquired += 1
        return True

    def release(self) -> None:
        self.released += 1


def _local_api(
    *,
    provider: AuditIntegrityProvider | None = None,
    guard: _StubGuard | None = None,
    limits: AuditVerificationLimits | None = None,
) -> tuple[LocalMemoryAPI, MagicMock, MagicMock, MagicMock]:
    permission = MagicMock()
    permission.decide.return_value = SimpleNamespace(allowed=True, rule="test", axis=None)
    # 审计入口属组织级（ENTRY_RULES 里 SpaceAxis.ORG），PR2 起由 PDP 终局裁决，
    # 不再回落 permission 的 ACL 判据——断言也随之落在 authorizer 上。
    authorizer = MagicMock(spec=Authorizer)
    authorizer.management_grant_store.return_value = None
    authorizer.management_grant_stores.return_value = []
    authorizer.authorize.return_value = AuthorizationDecision.allow("test")
    authorizer.routing_fields.return_value = ()
    audit_logger = MagicMock()
    governor = MagicMock()
    governor.audit.return_value = []
    api = LocalMemoryAPI(
        engine=MagicMock(),
        permission=permission,
        scheduler=MagicMock(),
        policy=MagicMock(),
        governor=governor,
        audit_logger=audit_logger,
        space=MagicMock(),
        ingest_jobs=MagicMock(),
        audit_integrity_provider=provider,
        audit_verify_guard=guard,
        audit_verify_limits=limits,
        authorizer=authorizer,
    )
    return api, authorizer, audit_logger, governor


def test_verify_audit_without_provider_returns_unsupported() -> None:
    """未装配 provider：诚实返回 unsupported，不抛错、不降级成 clean。"""
    api, authorizer, _, _ = _local_api()

    result = api.verify_audit(
        security=internal_context(ScopedAuthenticator(Scope(org="system", user="auditor")))
    )

    assert authorizer.authorize.call_args.kwargs["resource"].action is Action.VERIFY_AUDIT
    assert result.status is AuditIntegrityStatus.UNSUPPORTED
    assert result.checked_count == 0
    assert result.high_water_mark == 0
    assert result.detail == "audit integrity provider not configured"
    assert result.to_body()["status"] == "unsupported"


def test_verify_audit_with_provider_returns_result_and_releases_guard() -> None:
    """装配 provider：结果透传，WorkloadGuard 槽位在 finally 中归还（含异常路径外）。"""
    provider = _StubProvider()
    guard = _StubGuard()
    api, _, _, _ = _local_api(provider=provider, guard=guard)

    result = api.verify_audit(
        security=internal_context(ScopedAuthenticator(Scope(org="system", user="auditor"))),
        after_sequence=3,
        page_size=50,
        max_samples=2,
        anchor_policy="skip",
    )

    assert result.status is AuditIntegrityStatus.CLEAN
    assert provider.verify_kwargs == {
        "after_sequence": 3,
        "page_size": 50,
        "max_samples": 2,
        "anchor_policy": "skip",
    }
    assert guard.acquired == 1
    assert guard.released == 1


def test_verify_audit_rejected_when_workload_budget_exhausted() -> None:
    """guard 耗尽即拒绝（fail-closed），不执行重计算、不占用 provider。"""
    provider = _StubProvider()
    guard = _StubGuard(capacity=0)
    api, _, audit_logger, _ = _local_api(provider=provider, guard=guard)

    with pytest.raises(RateLimitedError, match="workload budget"):
        api.verify_audit(
            security=internal_context(ScopedAuthenticator(Scope(org="system", user="auditor")))
        )

    assert provider.verify_kwargs is None
    assert audit_logger.record.call_count == 1
    limited = audit_logger.record.call_args.args[0]
    assert limited.decision == "allow"
    assert limited.detail["permission_reason"] == "permission check passed"
    assert limited.detail["workload_guard"] == "exhausted"


def test_verify_audit_releases_guard_when_provider_raises() -> None:
    calls: list[str] = []
    provider = _StubProvider(error=AuditIntegrityError("verification failed"), calls=calls)
    guard = _StubGuard()
    api, _, audit_logger, _ = _local_api(provider=provider, guard=guard)

    def _record_call(_event) -> None:
        calls.append("audit.record")

    audit_logger.record.side_effect = _record_call
    actor = Scope(org="acme", user="auditor")

    with pytest.raises(AuditIntegrityError, match="verification failed"):
        api.verify_audit(security=internal_context(ScopedAuthenticator(actor)))

    assert calls == ["audit.record", "provider.verify"]
    assert audit_logger.record.call_count == 1
    recorded = audit_logger.record.call_args.args[0]
    assert recorded.actor == actor
    assert recorded.action == "verify_audit"
    assert recorded.decision == "allow"
    assert recorded.target == Scope()
    assert recorded.occurred_at is not None
    assert guard.acquired == 1
    assert guard.released == 1


def test_verify_audit_clamps_requests_to_trusted_server_limits() -> None:
    provider = _StubProvider()
    api, _, _, _ = _local_api(
        provider=provider,
        guard=_StubGuard(),
        limits=AuditVerificationLimits(max_page_size=50, max_samples=2),
    )

    api.verify_audit(
        security=internal_context(ScopedAuthenticator(Scope(org="system", user="auditor"))),
        page_size=51,
        max_samples=3,
    )

    assert provider.verify_kwargs == {
        "after_sequence": 0,
        "page_size": 50,
        "max_samples": 2,
        "anchor_policy": "if_configured",
    }


def test_verify_audit_truncates_provider_samples_to_effective_limit() -> None:
    samples = tuple(
        Proof(
            format_version=1,
            sequence=sequence,
            previous_digest="0" * 64,
            digest=f"{sequence:064x}",
            key_id="kp-1",
            key_epoch=1,
        )
        for sequence in range(1, 4)
    )
    provider = _StubProvider(
        AuditVerificationResult(
            status=AuditIntegrityStatus.TAMPERED,
            checked_count=3,
            error_count=3,
            truncated=False,
            high_water_mark=3,
            key_epoch_range=(1, 1),
            anchor=AnchorState(checked=False),
            samples=samples,
        )
    )
    api, _, _, _ = _local_api(provider=provider, guard=_StubGuard())

    result = api.verify_audit(
        security=internal_context(ScopedAuthenticator(Scope(org="system", user="auditor"))),
        max_samples=2,
    )

    assert [sample.sequence for sample in result.samples] == [1, 2]
    assert result.truncated is True


def test_audit_and_verify_use_distinct_management_plane_actions() -> None:
    """两个审计入口取各自的管理面动作，不共用一个。

    PR1 时 ``audit`` 复用通用 ``READ``，是「空目标 + READ 即平台管理员」这一惯用法的
    残留。PR2 起组织级入口由 PDP 按封闭的管理面动作裁决：``audit`` 取 ``READ_AUDIT``、
    ``verify_audit`` 取 ``VERIFY_AUDIT``。两者不再共用一个动作，否则「能读自己的数据」
    与「能读全组织的审计流水」在判定入参上长得一模一样。
    """
    api, authorizer, _, _ = _local_api()
    security = internal_context(ScopedAuthenticator(Scope(org="system", user="auditor")))

    api.audit({}, security=security)
    assert authorizer.authorize.call_args.kwargs["resource"].action is Action.READ_AUDIT

    authorizer.authorize.reset_mock()
    api.verify_audit(security=security)
    assert authorizer.authorize.call_args.kwargs["resource"].action is Action.VERIFY_AUDIT


def test_provider_requires_dedicated_verify_guard() -> None:
    with pytest.raises(ValidationError, match="dedicated audit_verify_guard"):
        _local_api(provider=_StubProvider())


def test_audit_integrity_without_security_wiring_fails_closed() -> None:
    """配置了 audit_integrity 段但 SecurityRuntime 未引用它：拒绝启动。

    接口先行期这段配置因「无注册实现」失败；PR3 实装后失败语义收窄为接线守卫——
    audit_integrity 只能经 security.params.audit_integrity 显式启用，只配段不接线
    会让部署以为已启用链式证明，实际仍是普通审计（fail-open），必须拦下。
    """
    config = Config.from_dict({"audit_integrity": {"default": {"target": "chained_hmac"}}})

    with pytest.raises(ValidationError, match="没有 SecurityRuntime 引用它"):
        build_kernel(config=config)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"after_sequence": -1},
        {"after_sequence": True},
        {"page_size": 0},
        {"page_size": "100"},
        {"max_samples": -1},
        {"max_samples": False},
        {"anchor_policy": "always"},
    ],
)
def test_verify_audit_validates_direct_api_parameters(kwargs) -> None:
    api, _, _, _ = _local_api()

    with pytest.raises(ValidationError):
        api.verify_audit(
            security=internal_context(ScopedAuthenticator(Scope(org="system", user="auditor"))),
            **kwargs,
        )


def test_verify_audit_signature_is_keyword_only_server_side_params() -> None:
    """PEP 入参只有 security 与四个服务端验证参数：不接受调用方传入 digest/key/proof。"""
    params = inspect.signature(LocalMemoryAPI.verify_audit).parameters
    assert list(params) == [
        "self",
        "security",
        "after_sequence",
        "page_size",
        "max_samples",
        "anchor_policy",
    ]
    for name in ("security", "after_sequence", "page_size", "max_samples", "anchor_policy"):
        assert params[name].kind is inspect.Parameter.KEYWORD_ONLY


def test_verify_audit_releases_guard_when_attempt_log_fails() -> None:
    """
    验证尝试的审计追加失败也必须归还 guard 槽位（PR3-07）：尝试日志写在 acquire
    之后，若不在 release 的 finally 保护内，反复失败会持续占用并发预算，数据库恢复
    后验证仍被容量拒绝。
    """
    provider = _StubProvider()
    guard = _StubGuard()
    api, _, audit_logger, _ = _local_api(provider=provider, guard=guard)
    audit_logger.record.side_effect = AuditIntegrityError("protected audit append failed")

    with pytest.raises(AuditIntegrityError, match="protected audit append failed"):
        api.verify_audit(
            security=internal_context(ScopedAuthenticator(Scope(org="acme", user="auditor")))
        )

    assert guard.acquired == 1
    assert guard.released == 1
