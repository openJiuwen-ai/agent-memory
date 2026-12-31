# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Data-plane write: add/batch and write-target resolution."""

from __future__ import annotations

import asyncio
import copy
import hashlib
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, Self

from jiuwen_memory.api.capability import CAPABILITY_ACTOR
from jiuwen_memory.api.collective import validate_collective_input
from jiuwen_memory.api.memory_api_impl.continuity_ops import _Skipped
from jiuwen_memory.common.errors import (
    AgentMemoryError,
    BackendError,
    ConflictError,
    PermissionDeniedError,
    PolicyError,
    ValidationError,
    WriteIncompleteError,
    is_item_level_error,
)
from jiuwen_memory.common.log import get_logger
from jiuwen_memory.common.loop_runner import run_coro_sync
from jiuwen_memory.common.media.video_errors import public_video_error
from jiuwen_memory.common.security import principal
from jiuwen_memory.common.security.privacy.base import privacy_operation
from jiuwen_memory.common.security.types import Action, RequestSecurityContext
from jiuwen_memory.common.trace import TraceLevel, traced
from jiuwen_memory.common.type_def import (
    COORDS_KEY,
    PRODUCER_CREDENTIAL_KEY,
    PRODUCER_PRINCIPAL_KEY,
    ROUTE_CTX_KEY,
    Context,
    MemoryUnit,
    MetadataValueType,
    Modality,
    Scope,
)
from jiuwen_memory.common.type_def.continuity import ContinuityWrite
from jiuwen_memory.common.type_def.memory import DIRECT_KIND_KEY
from jiuwen_memory.construction.router import (
    RouteContext,
    RouteDecision,
    degraded_reasons,
    fill_missing_tag_keys,
    reject_kernel_coords,
)
from jiuwen_memory.control import collective
from jiuwen_memory.control.executor import ExecutorLane
from jiuwen_memory.control.ingest_job import ForgetAccess, ingest_forget
from jiuwen_memory.control.pipeline import NO_FALLBACK_MEMORY_TYPES
from jiuwen_memory.control.types import (
    AddReceipt,
    BatchWriteItem,
    BatchWriteOutcome,
    BatchWriteResult,
)

from .local_support import (
    MERGE_EXTRACT_KEY,
    _reject_foreign_routed_scope,
    _reject_foreign_write_scope,
    _reject_invalid_content,
    _reject_invalid_event_time,
    _reject_kernel_system_metadata,
    _reject_non_scalar_metadata,
    _reject_route_tag_keys,
    _space_level_scope,
    _strip_transient_metadata,
    _take_coords,
    _take_merge_extract,
    _TrustedRequestTarget,
    _truthy_metadata,
    _validate_message_role,
    _with_author_marks,
    _write_permission_context,
)

_MAX_ADD_RECEIPTS = 512


def _receipt_key(identity: Scope, operation_id: str) -> tuple[str, str, str, str, str]:
    """Receipts are scoped to the authenticated subject, never just the op id."""
    return (
        identity.org,
        identity.user,
        identity.agent,
        identity.session,
        operation_id,
    )


def _batch_receipt_scope(scope: Scope | None, identity: Scope) -> Scope:
    """Normalize the batch-level scope stored on a receipt.

    A receipt belongs to one subject: the org axis always carries the caller's org, so a
    faithful replay is not rejected merely because the batch was written without an
    explicit batch-level scope (or with one that omits the org).
    """
    if scope is None:
        return Scope(org=identity.org)
    if not scope.org:
        return replace(scope, org=identity.org)
    return scope


def _copy_batch_result(result: BatchWriteResult) -> BatchWriteResult:
    """Deep copy of a batch result so caller mutation cannot reach a stored receipt.

    ``BatchWriteItem`` and ``MemoryUnit`` are mutable dataclasses, so copying the
    outcome and its ``units`` list alone still shares the item (whose ``scope`` is the
    authorization basis) and every unit. Both are copied all the way down.
    """
    return BatchWriteResult(
        outcomes=[
            replace(
                outcome,
                item=copy.deepcopy(outcome.item),
                units=copy.deepcopy(outcome.units),
            )
            for outcome in result.outcomes
        ]
    )


def _copy_receipt(receipt: AddReceipt) -> AddReceipt:
    """Independent snapshot of a receipt, so probing it cannot rewrite the record."""
    return replace(
        receipt,
        scope=replace(receipt.scope),
        outputs=tuple(dict(output) for output in receipt.outputs),
        units=copy.deepcopy(receipt.units),
        write_scopes=tuple(replace(scope) for scope in receipt.write_scopes),
        batch_result=(
            None if receipt.batch_result is None else _copy_batch_result(receipt.batch_result)
        ),
    )


def _receipt_write_scopes(receipt: AddReceipt) -> list[Scope]:
    """Scopes a receipt probe or replay must re-authorize.

    Taken from the snapshot recorded at commit time, never from the mutable
    ``BatchWriteItem.scope`` of a stored outcome. An all-rejected batch has no committed
    item, so its snapshot is the receipt scope: probing and replaying authorize the same
    thing instead of one path skipping authorization entirely.
    """
    recorded = receipt.write_scopes or (receipt.scope,)
    return [replace(scope) for scope in recorded]


def _created_in_operation(unit: MemoryUnit, started: datetime) -> bool:
    """Whether ``unit`` was created by this call, using its ingest stamp.

    ``t_ingest`` is written by the engine when the unit is created, before the write
    returns. A dedup hit returns a unit whose ingest stamp predates ``started``. No
    tolerance window is used: both timestamps come from the same clock in one call.
    """
    created_at = unit.temporal.t_ingest
    if created_at is None:
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    return created_at >= started


def _batch_content_digest(items: Sequence[object]) -> str:
    """Replay identity of one batch: the ordered item contents, nothing else.

    Mirrors the single-item receipt, which digests only ``content``: scopes and metadata
    are re-authorized on replay rather than hashed. Each content is length-prefixed, so
    item boundaries survive contents that themselves contain any byte — a plain
    separator cannot tell ``["a", "b"]`` from ``["a\\0b"]``.
    """
    digest = hashlib.sha256()
    for item in items:
        content = getattr(item, "content", None)
        raw = (content if isinstance(content, str) else "").encode("utf-8")
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return digest.hexdigest()


def _batch_write_scopes(result: BatchWriteResult, fallback: Scope) -> tuple[Scope, ...]:
    """The scopes a batch receipt must be authorized against, snapshotted at commit.

    Committed items are the real resources. A batch that committed nothing has no such
    scope, so the receipt scope stands in: probing and replaying still authorize instead
    of skipping authorization. Scopes are copied, never aliased to the result.
    """
    scopes = tuple(
        replace(outcome.item.scope)
        for outcome in result.outcomes
        if outcome.units and isinstance(outcome.item.scope, Scope)
    )
    return scopes or (replace(fallback),)


logger = get_logger("jiuwen_memory.api.memory_api_impl.local_memory_api")


def _llm_lane() -> ExecutorLane:
    return ExecutorLane.LLM


def _io_lane() -> ExecutorLane:
    return ExecutorLane.IO


def _with_producer_marks(
    metadata: dict[str, Any] | None, security: RequestSecurityContext
) -> dict[str, Any] | None:
    """经验写入的生产者标记（mem2.0 §2.1）：认证结果写进两个内核保留键。

    生产者主体与凭据指纹都取认证结果（``AuthContext``），覆盖请求中的同名键——
    调用方自报的接入方标识不可信，补报核对与外部结果阈值都按生产者取值，不能让
    请求冒用其他接入方。评价算子从这两个键与 ``scope.org`` 组出轨迹记录的
    ``producer``（构建层按不变量不接触调用身份，F07）。

    只对 ``memory_type`` 为 ``experience`` 的写入生效；其余写入不带这两个键。
    调用点在保留键校验之后（先拒调用方占用，再由内核写入，与
    ``_with_author_marks`` 同一次序）。主体维全空的调用方跳过（运维通道，同
    ``_with_author_marks`` 的门控——经验写入在评价算子按「缺少生产者标记」拒绝）。
    """
    memory_type = str((metadata or {}).get("memory_type", "")).strip()
    if memory_type not in NO_FALLBACK_MEMORY_TYPES:
        return metadata
    actor = security.auth.actor
    if not actor.user and not actor.agent:
        return dict(metadata or {}) if metadata else metadata
    producer_principal, _agent = principal.derive_author(actor)
    return {
        **(metadata or {}),
        PRODUCER_PRINCIPAL_KEY: producer_principal,
        PRODUCER_CREDENTIAL_KEY: security.auth.credential_id,  # 空串也写入，不省略键
    }


class WriteOpsMixin:
    """Data-plane write: add/batch and write-target resolution."""

    async def _finish_video_archive(
        self, archive, resource_id, scope, security, units=None, error=None
    ):
        failed = bool(error)
        code = public_video_error(str(error)) if failed else None
        details = {"error_code": code} if code and code != "video_processing_failed" else {}
        # Core memory has its own commit receipt; archive scheduling cannot roll it back.
        try:
            await self._run_blocking(
                _io_lane(),
                archive.record_completion,
                resource_id,
                scope,
                units,
                failed,
                **details,
            )
            await self._run_blocking(
                _io_lane(),
                archive.complete_native,
                resource_id,
                scope,
                self,
                security,
                units,
                failed,
                **details,
            )
        except Exception as exc:
            logger.warning("Video archive completion deferred error_type=%s", type(exc).__name__)
            try:
                await self._run_blocking(_io_lane(), archive.kick_native, scope, self, security)
            except Exception as recovery_error:
                logger.warning(
                    "Video archive recovery deferred error_type=%s",
                    type(recovery_error).__name__,
                )

    @classmethod
    def with_capture_writer(cls, **kwargs) -> tuple[Self, Callable[..., list[MemoryUnit]]]:
        """Return the trusted writer separately so it stays off the public memory API."""
        api = cls(**kwargs)
        return api, api._write_captured_user_profile

    def _write_captured_user_profile(
        self, content: str, scope: Scope, *, security: RequestSecurityContext, operation_id: str,
    ) -> list[MemoryUnit]:
        """Save a verified Local user statement through the authorized direct writer."""
        auth = security.auth
        actor = auth.actor
        local_identity = (
            auth.auth_method == "local_token" and not auth.delegation_id
            and bool(actor.user or actor.agent)
        )
        own_scope = Scope(org=actor.org, space=scope.space, user=actor.user, agent=actor.agent)
        bound_project = bool(scope.space) and actor.space in ("", scope.space)
        if not local_identity or not bound_project or scope != own_scope:
            raise PermissionDeniedError("Local user profile must use the installation's own scope")
        return asyncio.run(self._add_impl(
            content, scope, Modality.TEXT, security=security, operation_id=operation_id,
            system_metadata={
                "infer": False, "merge_extract": False,
                "message_role": "user", "source_app": "autoswarm",
            },
            trusted_metadata={"memory_class": "user_profile"},
        ))

    def add(
        self,
        content: str,
        scope: Scope,
        source: Modality = Modality.TEXT,
        *,
        security: RequestSecurityContext,
        assets: list[str] | None = None,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        event_time: datetime | None = None,
        continuity: ContinuityWrite | None = None,
        operation_id: str | None = None,
    ) -> list[MemoryUnit]:
        return run_coro_sync(
            self.add_async(
                content,
                scope,
                source,
                security=security,
                assets=assets,
                tags=tags,
                system_metadata=system_metadata,
                user_metadata=user_metadata,
                occurred_at=occurred_at,
                event_time=event_time,
                continuity=continuity,
                operation_id=operation_id,
            )
        )

    def _authorize_and_check(self, security, target, permission_context, coords, metadata):
        """鉴权 + 空间可写性检查：都是同步 I/O，放在同一工作线程里执行。"""
        auth = self._authorize(security, target, Action.WRITE, "add", context=permission_context)
        self._authorize_experience_space(security, coords, metadata)
        self._ensure_space_writable(target)
        return auth

    @privacy_operation
    @traced("add_async", component="MemoryAPI", level=TraceLevel.DEBUG)
    async def add_async(
        self,
        content: str,
        scope: Scope,
        source: Modality = Modality.TEXT,
        *,
        security: RequestSecurityContext,
        assets: list[str] | None = None,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        event_time: datetime | None = None,
        continuity: ContinuityWrite | None = None,
        operation_id: str | None = None,
    ) -> list[MemoryUnit]:
        if system_metadata is not None and "sources" in system_metadata:
            metadata = dict(system_metadata)
            sources = metadata.pop("sources")
            _reject_invalid_event_time(event_time)
            _reject_non_scalar_metadata(user_metadata, field_name="user_metadata")
            validate_collective_input(content, source, assets, continuity)
            if security.attributes.get(CAPABILITY_ACTOR):
                return await self._add_agent_capability(
                    sources, scope, security, metadata["target_agent_id"], user_metadata,
                )
            return await self._add_collective(
                sources,
                scope,
                security=security,
                system_metadata=metadata,
                user_metadata=user_metadata,
                tags=tags,
                occurred_at=occurred_at,
                event_time=event_time,
                operation_id=operation_id,
            )
        _validate_message_role(system_metadata, continuity=continuity)
        if continuity is not None:
            # The continuity path is synchronous and its writer bridges to the async
            # engine with its own loop; run it off the caller's event loop.
            return await asyncio.to_thread(
                self._continuity_add,
                content,
                scope,
                security=security,
                continuity=continuity,
                tags=tags,
                event_time=event_time,
                source=source,
                assets=assets,
                system_metadata=system_metadata,
                user_metadata=user_metadata,
                occurred_at=occurred_at,
            )
        return await self._add_impl(
            content,
            scope,
            source,
            security=security,
            assets=assets,
            tags=tags,
            system_metadata=system_metadata,
            user_metadata=user_metadata,
            occurred_at=occurred_at,
            event_time=event_time,
            operation_id=operation_id,
        )

    @contextmanager
    def _bind_forget(self, security: RequestSecurityContext):
        auth = security.auth
        handler = None
        if auth.actor.user and not auth.delegation_id:
            handler = partial(self._forget_access, security)
        token = ingest_forget.set(handler)
        try:
            yield
        finally:
            ingest_forget.reset(token)

    def _forget_access(self, security: RequestSecurityContext, scope: Scope) -> ForgetAccess:
        """只提供本人的授权读删操作，复用各入口的权限检查和审计。"""
        if security.auth.actor.user != scope.user:
            raise PermissionDeniedError("forget")

        def search_ids(subject: str, limit: int) -> list[str]:
            result = self.search(subject, Context(scope=scope), top_k=limit, security=security)
            if result.errors:
                # 候选不完整时终止本次遗忘，不透传通道错误细节。
                raise BackendError("Forget candidate retrieval incomplete")
            return [item.unit_id for item in result.items]

        return ForgetAccess(
            recent=lambda limit: self.list(scope, limit=limit, security=security),
            search_ids=search_ids,
            get=lambda uid: self.get(uid, scope, security=security),
            delete=lambda selector, prepare: self._delete_with_preflight(
                selector, security=security, before_commit=prepare,
            ),
        )

    async def _add_impl(
        self,
        content: str,
        scope: Scope,
        source: Modality = Modality.TEXT,
        *,
        security: RequestSecurityContext,
        assets: list[str] | None = None,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        event_time: datetime | None = None,
        trusted_metadata: dict[str, MetadataValueType] | None = None,
        source_ref: str = "",
        operation_id: str | None = None,
    ) -> list[MemoryUnit]:
        with (
            self._receipt_claim(security.auth.actor, operation_id),
            self._bind_forget(security),
        ):
            return await self._add_impl_body(
                content,
                scope,
                source,
                security=security,
                assets=assets,
                tags=tags,
                system_metadata=system_metadata,
                user_metadata=user_metadata,
                occurred_at=occurred_at,
                event_time=event_time,
                trusted_metadata=trusted_metadata,
                source_ref=source_ref,
                operation_id=operation_id,
            )

    async def _add_impl_body(
        self,
        content: str,
        scope: Scope,
        source: Modality = Modality.TEXT,
        *,
        security: RequestSecurityContext,
        assets: list[str] | None = None,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        event_time: datetime | None = None,
        trusted_metadata: dict[str, MetadataValueType] | None = None,
        source_ref: str = "",
        operation_id: str | None = None,
    ) -> list[MemoryUnit]:
        _reject_invalid_event_time(event_time)
        identity = security.auth.actor
        _reject_invalid_content(content)
        content_digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        if operation_id:
            existing = getattr(self, "_add_receipts", {}).get(_receipt_key(identity, operation_id))
            if existing is not None:
                self._check_receipt_replay_scope(security, identity, scope, existing)
                if existing.batch_result is not None:
                    # 回执表按主体 × operation_id 共用：批量写入占了的 ID 不能再给单条用。
                    raise ConflictError("operation_id was already used for a batch write")
                await self._run_blocking(
                    _io_lane(),
                    self._authorize,
                    security,
                    existing.scope,
                    Action.WRITE,
                    "add",
                    context=_write_permission_context(existing.scope, None, None),
                )
                if existing.content_digest and existing.content_digest != content_digest:
                    raise ConflictError(
                        "operation_id was already used for different content"
                    )
                return [
                    _strip_transient_metadata(unit)
                    for unit in copy.deepcopy(list(existing.units))
                ]
        # 三项校验都在落点解析之前：解析会往 system_metadata 塞判定产物与瞬态的
        # route_ctx（非标量），先校验才是校调用方给的那份。
        # 坐标先取出：它是嵌套字典，留在参数袋里会被下面的标量校验拒绝。
        coords, system_metadata = _take_coords(system_metadata, enabled=self._routing_enabled())
        merge_extract, system_metadata = _take_merge_extract(
            system_metadata, self._merge_extract_default
        )
        # 创建边界：创建期归属键（sync_created_by / sync_initial_digest）在此可写。
        _reject_kernel_system_metadata(system_metadata, creation=True)
        _reject_route_tag_keys(system_metadata, self._route_table.tag_keys)
        _reject_non_scalar_metadata(system_metadata, field_name="system_metadata")
        _reject_non_scalar_metadata(user_metadata, field_name="user_metadata")
        _validate_message_role(system_metadata)
        reject_kernel_coords(coords)
        # Only internal writers supply these kernel-owned fields. Public
        # metadata has already passed the reserved-prefix check, with no bypass flag.
        if trusted_metadata:
            system_metadata = {**(system_metadata or {}), **trusted_metadata}
        self._require_trusted_context(
            security, _TrustedRequestTarget(Action.WRITE, "add", Scope(org=identity.org))
        )
        # mutation 前审计完整性预检与故障隔离（PR3-08/R3，计划 §9.3）：路由解析前执行，
        # 防止 _write_target → _ensure_fallback_space 在 degraded/损坏状态下创建
        # fallback 空间（T1：隐式建空间发生在审计预检之前）。
        await self._run_blocking(_io_lane(), self._ensure_audit_integrity_healthy)
        target, system_metadata = await self._run_blocking(
            _llm_lane(), self._write_target, scope, security, coords, content, system_metadata
        )
        permission_tags = tags
        if self._privacy is not None and tags is not None:
            permission_tags = [self._privacy.preview(tag) for tag in tags]
        permission_context = _write_permission_context(target, permission_tags, system_metadata)
        auth = await self._run_blocking(
            _io_lane(),
            self._authorize_and_check,
            security,
            target,
            permission_context,
            coords,
            system_metadata,
        )
        write_started = datetime.now(UTC)
        # Entry points bind the source only after checking the grant/installation.
        # Caller-supplied source keys and operation receipts never select a classifier.
        kind = security.attributes.get("document.direct_kind")
        direct_text = (
            kind in {"profile", "fact", "daily_log", "agent"}
            and source == Modality.TEXT and not trusted_metadata
        )
        if direct_text and self._document_mode and not self._routing_enabled():
            system_metadata = {**(system_metadata or {}), DIRECT_KIND_KEY: kind}
        archive = self.video_resources if source == Modality.VIDEO else None
        archive_id = None
        if archive is not None:
            content, archive_id = await self._run_blocking(
                _io_lane(),
                archive.prepare_native,
                content,
                target,
                self,
                security,
                system_metadata or {},
            )
        try:
            units = await self._commands.write(
                content,
                target,
                source,
                assets=assets,
                tags=tags,
                system_metadata=_with_author_marks(
                    _with_producer_marks(system_metadata, security),
                    self._resource_principal(security, Action.WRITE, target),
                ),
                user_metadata=user_metadata,
                occurred_at=occurred_at,
                merge_extract=merge_extract,
                **({"event_time": event_time} if event_time is not None else {}),
                **({"source_ref": source_ref} if source_ref else {}),
            )
        except BaseException as error:
            if archive_id is not None:
                await self._finish_video_archive(archive, archive_id, target, security, error=error)
            raise
        for unit in units:
            _strip_transient_metadata(unit)
        outputs = tuple(
            {
                "unit_id": unit.id,
                # A dedup hit returns the pre-existing unit, so an unconditional
                # ``True`` would misreport reused memory as newly created.
                "created": _created_in_operation(unit, write_started),
            }
            for unit in units
        )
        if operation_id:
            # 快照而非引用：返回给调用方的 unit 与判权 scope 都可变，缓存必须是独立副本。
            self._record_receipt(
                identity,
                AddReceipt(
                    operation_id=operation_id,
                    scope=replace(target),
                    outputs=tuple(dict(output) for output in outputs),
                    committed_at=datetime.now(UTC),
                    content_digest=content_digest,
                    units=copy.deepcopy(tuple(units)),
                    write_scopes=(replace(target),),
                ),
            )
        await self._run_blocking(
            _io_lane(), self._log, identity, "add", target_scope=target, detail=auth
        )
        if archive_id is not None:
            await self._finish_video_archive(archive, archive_id, target, security, units)
        return units

    # -- 写入回执：单条与批量共用 ---------------------------------------------------

    @contextmanager
    def _receipt_claim(self, identity: Scope, operation_id: str | None):
        """Hold ``operation_id`` for one subject while its write is in flight.

        Two concurrent calls with the same ID would both miss the receipt table and
        both write; the second one fails fast with ``ConflictError`` instead.
        """
        claim = _receipt_key(identity, operation_id) if operation_id else None
        if claim is not None:
            with self._receipt_guard:
                if claim in self._add_inflight:
                    raise ConflictError("operation_id is already in progress")
                self._add_inflight.add(claim)
        try:
            yield
        finally:
            if claim is not None:
                with self._receipt_guard:
                    self._add_inflight.discard(claim)

    def _check_receipt_replay_scope(
        self,
        security: RequestSecurityContext,
        identity: Scope,
        requested: Scope,
        existing: AddReceipt,
    ) -> None:
        """A receipt is a read of committed memory: the trusted context and the requested
        target must line up with the receipt before anything is authorized or returned.

        A caller may not replay an ID against another organization, space or subject.
        Only the axes the request actually names are compared, so a faithful replay
        passes unchanged while a narrowed or widened request is rejected.
        """
        self._require_trusted_context(
            security, _TrustedRequestTarget(Action.WRITE, "add", Scope(org=identity.org))
        )
        if existing.scope.org != identity.org:
            raise PermissionDeniedError("receipt belongs to another organization")
        for field in ("space", "user", "agent", "session"):
            if getattr(requested, field) and getattr(requested, field) != getattr(
                existing.scope, field
            ):
                raise PermissionDeniedError(f"receipt belongs to another {field}")

    def _record_receipt(self, identity: Scope, receipt: AddReceipt) -> None:
        """Store one write receipt; beyond the cap the oldest are dropped and marked evicted.

        The table is process-local: a reload clears it, and an evicted receipt is
        indistinguishable from "never written" unless the eviction mark survives, which
        is why the mark is kept in a separate set.
        """
        key = _receipt_key(identity, receipt.operation_id)
        with self._receipt_guard:
            self._add_receipts[key] = receipt
            self._evicted_receipts.discard(key)
            receipts = self._add_receipts
            if len(receipts) > _MAX_ADD_RECEIPTS:
                for stale in list(receipts)[: len(receipts) - _MAX_ADD_RECEIPTS]:
                    receipts.pop(stale, None)
                    self._evicted_receipts.add(stale)

    async def _replay_batch(
        self, security: RequestSecurityContext, existing: AddReceipt, content_digest: str
    ) -> BatchWriteResult:
        """Return the first result of a batch write without writing again.

        Authorization reuses :func:`_receipt_write_scopes`, the same rule the probe uses,
        so an all-rejected batch is authorized here too instead of replaying a historical
        result with no check at all. The digest check comes last so a mismatch is only
        reported to a caller allowed to see the original result. Each replay hands back
        an independent copy: a caller mutating it must not poison the next replay.
        """
        for target in _receipt_write_scopes(existing):
            await self._run_blocking(
                _io_lane(),
                self._authorize,
                security,
                target,
                Action.WRITE,
                "add",
                context=_write_permission_context(target, None, None),
            )
        if existing.content_digest and existing.content_digest != content_digest:
            raise ConflictError("operation_id was already used for different content")
        return _copy_batch_result(existing.batch_result)

    @staticmethod
    def supports_operation_receipt() -> bool:
        # The receipt table is created in LocalMemoryAPI.__init__; declaring it is what
        # lets the sync engine probe a lost write instead of guessing by hasattr.
        return True

    def receipt_evicted(
        self, operation_id: str, *, security: RequestSecurityContext
    ) -> bool:
        """Whether this subject's receipt was evicted, not merely never written."""
        identity = security.auth.actor
        with self._receipt_guard:
            return _receipt_key(identity, operation_id) in self._evicted_receipts

    def operation_receipt(
        self, operation_id: str, scope: Scope, *, security: RequestSecurityContext
    ) -> AddReceipt | None:
        """Trusted in-process receipt probe; not exposed through HTTP or tools.

        ``scope`` is matched exactly against the receipt scope: a batch written without a
        batch-level ``scope`` is stored under ``Scope(org=caller org)`` and is found by
        probing with that org. A batch receipt is re-authorized on the scopes snapshotted
        at commit time, because the stored batch-level scope may be an organization-only
        placeholder. The returned receipt is an independent copy: mutating it cannot
        change what a later replay authorizes on or returns.
        """
        identity = security.auth.actor
        with self._receipt_guard:
            receipt = getattr(self, "_add_receipts", {}).get(
                _receipt_key(identity, operation_id)
            )
        if receipt is None or receipt.scope != scope:
            return None
        self._require_trusted_context(
            security,
            _TrustedRequestTarget(Action.WRITE, "operation_receipt", receipt.scope),
        )
        for target in _receipt_write_scopes(receipt):
            self._authorize(
                security,
                target,
                Action.WRITE,
                "operation_receipt",
                context=_write_permission_context(target, None, None),
            )
        return _copy_receipt(receipt)

    def _routes_by_decision(
        self,
        scope: Scope | None,
        coords: Mapping[str, str] | None,
        metadata: dict[str, Any] | None = None,
    ) -> bool:
        """本次写入是否交给归属判定：由参数袋里有没有 ``coords`` 键决定。

        判据取键的有无，不取 ``scope`` 的取值形态。「判定表非空」即
        :meth:`_routing_enabled`，取值来自配置的 ``router`` 命名空间：

        | 判定表非空 | ``coords`` 键 | ``scope.space`` | 处置 |
        |---|---|---|---|
        | 否 | 任意 | 任意 | 直写 |
        | 是 | 有 | 任意 | 走判定，``scope.space`` 不参与落点 |
        | 是 | 无 | 非空 | 直写 |
        | 是 | 无 | 空 | 拒绝：既未指定落点，也未请求判定 |

        **``middle=true`` 不判定**（群体记忆 F07「归属判定的生效范围」），按无 ``coords`` 键的三行
        处置。该路径把原文按 ``tier=WORKING`` 直接建索引（见
        :meth:`~control.engine_impl.in_memory_engine.InMemoryEngine._write_middle_path`），
        与 ``infer`` / ``procedural`` 的载体不同——后两者的原文进 ``message_store``、不参与
        检索。走判定分流则它落 fallback 且一个收窄维标签键都不落，随后在任何带 ``coords``
        的检索里被第二族谓词 ``IN ["", value]`` 静默排除，正是不变量 8 要避开的形态。

        **判据是调用方的一个动作，不是某个字段的缺省状态。** ``space`` 为空是调用方什么都
        没表达时的取值，拿它触发另一条处理路径等于由内核替调用方解读缺省值。

        **``space`` 非空不作反向判据。** 上游网关按自己的租户或应用标识填 ``space`` 是常见
        形态，那个取值不是本系统的空间标识。以它否决判定请求，这类接入方将无路可走——直写要求
        该空间已在本系统登记，未登记即判权拒绝，且内核不为调用方给的空间名自动创建（见
        :meth:`_ensure_fallback_space`）。判定请求因而优先；交出落点决定权是 ``coords`` 键
        的既定语义，真实落点又由返回的记忆单元携带。

        **键的有无与值的内容分开。** ``coords`` 为 ``{}`` 是合法的判定请求，表示「请判定，
        但本次没有业务坐标」——内核坐标由 ``kernel_coords`` 从身份填入。取值判空则这层意图
        只能退回缺省状态触发，正是本判据要避开的形态。

        **末行的拒绝替换的是原本的判权拒绝**：启用判定的部署里空 ``space`` 拿不到空间事实，
        报出 ``permission denied``，与真正的越权不可区分。未装配判定算子的部署不受影响——
        ``space`` 为空是那里的既有合法落点（``InMemoryEngine`` 要求 ``space`` 为空串），
        该拒绝不成立。
        """
        if not self._routing_enabled():
            return False
        if scope is not None and not isinstance(scope, Scope):
            # 类型校验须先于 scope.space，否则非 Scope 入参在这里得到的是 AttributeError
            # 而不是 ValidationError；直写路径的同名校验在本判据之后，兜不到这条。
            raise ValidationError("scope must be Scope")
        if coords is not None and not _truthy_metadata(metadata, "middle"):
            return True
        if scope is None or not scope.space:
            raise ValidationError(
                "写入落点未声明：给 scope.space 指定落点，"
                f"或给 system_metadata[{COORDS_KEY!r}] 交由归属判定"
            )
        if coords is not None:
            # 坐标本次不生效，记 WARNING 而不静默丢弃：「以为坐标生效了、其实没有」从
            # 调用侧看不出差别。排在落点校验之后——落点未声明时抛出的异常已是终局信号，
            # 再记一条告警只是噪声。
            logger.warning(
                "write: middle=true 不参与归属判定，本次 %r 不生效，落点取 scope.space",
                COORDS_KEY,
            )
        return False

    def _write_target(
        self,
        scope: Scope,
        security: RequestSecurityContext,
        coords: dict[str, str] | None,
        content: str,
        metadata: dict[str, Any] | None,
    ) -> tuple[Scope, dict[str, Any] | None]:
        """定妥本次写入的落点与要补写的判定产物。

        落点有两个来源，不叠加：请求判定即以判定结果为落点，``scope.space`` 不再参与。
        分流判据见 :meth:`_routes_by_decision`；走到本方法体内的只有三种形态：

        | 调用形态 | 落点 | 判定 |
        |---|---|---|
        | 给 ``space`` | 就是它（启用判定时归一为空间级两维） | 否 |
        | 给 ``coords`` + ``infer``/``procedural`` 为真 | fallback 空间作载体 | 在构建层 |
        | 给 ``coords`` + 其余情形 | 判定算子在候选集内选 | 在本层，整条内容作一条候选送判 |

        ``middle=true`` 不在表内：它在分流判据处即被排除，走第一行（见
        :meth:`_routes_by_decision`）。

        原文与消息维护落 fallback 空间，判定只改派生单元的 scope，引擎写入签名不变。
        """
        identity = self._resource_principal(security, Action.WRITE)
        if not self._routes_by_decision(scope, coords, metadata):
            return self._explicit_scope_target(scope, identity, metadata)
        _reject_foreign_routed_scope(scope, identity)
        outcome = self._routed_targets([(0, content, metadata)], security, coords)[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def _authorize_experience_space(
        self,
        security: RequestSecurityContext,
        coords: Mapping[str, str] | None,
        metadata: Mapping[str, Any] | None,
    ) -> None:
        """经验写入的缺省落点鉴权（v3 §2.1）：不带 ``coords`` 且 ``default_space``
        填了空间名时，写入者对这个空间的写权限无处校验。

        带 ``coords`` 的写入由落点判定计算候选空间时校验（现有逻辑）；不带时
        抽取算子把候选落点设为 ``default_space`` 解析的空间，在解析出落点之后、
        交给引擎之前，对它按写入动作鉴权，无权返回权限错误。``default_space``
        为 ``own`` 时落点就是写入落点，已由现有逻辑校验，此处空过。未配置
        经验的部署不在此报错——引擎的 profile 准入（§2.1 不回落）会拒绝。
        """
        memory_type = str((metadata or {}).get("memory_type", "")).strip()
        if memory_type not in NO_FALLBACK_MEMORY_TYPES or coords is not None:
            return
        default_space = self._experience_default_space
        if not default_space or default_space == "own":
            return
        identity = security.auth.actor
        self._authorize(
            security,
            Scope(org=identity.org, space=default_space),
            Action.WRITE,
            "add",
        )

    def _explicit_scope_target(
        self, scope: Scope | None, identity: Scope, metadata: dict[str, Any] | None
    ) -> tuple[Scope, dict[str, Any] | None]:
        """调用方传了 ``scope`` 的那条路径：不判定，只做归一与两项补齐。"""
        if scope is None:
            # 只有批量入口到得了这里：两级 scope 都缺省，批级参数袋又没请求判定。
            # 措辞与改造前一致——该形态在改造前后都是同一种调用错误。
            raise ValidationError("batch item scope is required")
        if not isinstance(scope, Scope):
            raise ValidationError("scope must be Scope")
        if not self._routing_enabled():
            return scope, metadata
        # 主体维校验与落盘 scope 归一同时生效，两者是同一件事的两半：归一把主体维从
        # 落盘键上去掉，校验保证去掉的那部分与调用方身份一致而不是被静默丢弃。未启用
        # 判定的部署两者都不做——落盘 scope 语义未变，跨主体写入照旧由判定链拒绝，
        # 拒绝类型也照旧是 PermissionDeniedError。
        _reject_foreign_write_scope(scope, identity)
        # 判定标签键在这条路径上同样补齐：不变量的定义域是落盘条目而非判定产物。
        # 不补则同一空间内两条写入路径产出的条目在带 coords 的检索里表现不同——
        # 判定路径写的能召回，这条路径写的被静默漏掉，且调用方不会收到任何提示。
        # 取值一律空串：本路径不经判定，「这条属于哪个项目」无从得知，而空串的语义
        # 是「不特定于任何坐标，因此对任何坐标都可见」，与判为否的条目同一待遇。
        return _space_level_scope(scope), fill_missing_tag_keys(
            metadata, self._route_table.tag_keys
        )

    def _routed_targets(
        self,
        entries: Sequence[tuple[Any, str, dict[str, Any] | None]],
        security: RequestSecurityContext,
        coords: dict[str, str] | None,
    ) -> dict[Any, tuple[Scope, dict[str, Any] | None] | Exception]:
        """交由归属判定的写入：整批一次判定，逐项产出落点与要补写的判定产物。

        入参每项是 ``(key, content, metadata)``，返回按 key 索引；判定失败的项返回异常对象
        而不抛出，由调用处按各自的 ``continue_on_error`` 语义处置——批量入口里一项失败不该
        使整批中止。

        **判定上下文每批只算一次。** ``coords`` 与 ``identity`` 批内恒定，候选空间集合与
        逐空间判权因而是同一份；逐项各算一次即把判权次数乘以批大小。判定本身也整批一次送判，
        理由见 :func:`~control.collective.routing.route_many`。
        """
        if not entries:
            return {}
        identity = security.auth.actor
        if not self._routing_enabled():
            # 防御性分支：两个调用点都经 _routes_by_decision 前置，未装配判定表时不会走到
            # 这里。留着是因为本方法的正确性不该依赖调用点记得先判——真到了这里，说明
            # 分流判据与本方法的前提脱了钩，报错比按空判定表继续算下去可诊断。
            error = ValidationError(
                f"system_metadata[{COORDS_KEY!r}] is not a routing request here: "
                "no routing table is configured, the decision path is unreachable"
            )
            return {key: error for key, _content, _metadata in entries}
        try:
            ctx = self._route_context(security, coords)
        except Exception as exc:  # noqa: BLE001 —— 上下文构造失败逐项回传，不中止整批
            return {key: exc for key, _content, _metadata in entries}

        resolved: dict[Any, tuple[Scope, dict[str, Any] | None] | Exception] = {}
        pending: list[tuple[Any, str, dict[str, Any]]] = []
        for key, content, metadata in entries:
            merged = dict(metadata or {})
            if _truthy_metadata(merged, "infer") or _truthy_metadata(merged, "procedural"):
                # 派生路径：判定在构建层逐条进行，本层只把上下文经瞬态键传下去。载体（原文与
                # 消息维护）落 fallback 空间——它是本次候选集内最窄的那个。
                #
                # **为什么走 system_metadata 而不是 extensions。** F04「运行时对象不塞进
                # metadata」要求这类调用级依赖统一经 ``Context.extensions`` 透传，但
                # ``add`` / ``batch_add`` 的签名里没有 ``Context`` 参数——``extensions``
                # 是检索侧的通道，写入路径上不存在，到不了引擎内部的抽取链路。本层与构建层
                # 之间唯一贯通的容器就是 ``system_metadata``。
                #
                # 因此它按瞬态键处置，三条约束把「不进持久元数据语义」这层意思补回来：
                # 编解码器序列化时剥除、不落盘（``TRANSIENT_SYSTEM_METADATA_KEYS``）；
                # 不进权限上下文（见 ``_write_permission_context``）；``MetadataValueType``
                # 不因它放宽，只在写入边界的标量校验里对该键单独放行。
                merged[ROUTE_CTX_KEY] = ctx
                resolved[key] = (ctx.fallback, merged)
                continue
            pending.append((key, content, merged))
        if pending:
            decisions = collective.route_many(
                self._router,
                [
                    self._privacy.preview(content) if self._privacy else content
                    for _key, content, _meta in pending
                ],
                ctx,
            )
            for (key, _content, merged), decision in zip(pending, decisions):
                merged.update(collective.decision_metadata(decision))
                if coords:
                    # coords 在入口被 _take_coords 取出，判定产物只回写标签与类别，
                    # 不塞回则 md 落盘（_md_path 读 coords.project）与影子索引
                    # （_project_of）都读不到坐标，long_term_memory 全落 memory/MEMORY.md。
                    # 与派生路径同处置：OrchestratingEvolver._route 从 ctx.coords 回写。
                    # coords 是瞬态键，dumps 进 unit_json 时剥除，但 md.write 与
                    # shadow.insert_units 在序列化之前从 unit 对象读，路径计算不受影响。
                    merged[COORDS_KEY] = dict(coords)
                resolved[key] = (decision.scope, merged)
            self._log_routing_degradation(identity, ctx, decisions)
        return resolved

    def _log_routing_degradation(
        self, identity: Scope, ctx: RouteContext, decisions: Sequence[RouteDecision]
    ) -> None:
        """把本批里没按判定原样落点的条数与逐原因计数记进审计。

        判定降级不阻断写入，因此在调用方看来它与「判定就是这么判的」完全一样：落点是
        fallback、内容照常落盘、不抛异常。``RouteDecision.reason`` 已经把原因区分开，但
        它止于本层——``decision_metadata`` 只回写判定标签与类别记录键，不带 reason，落盘
        条目上因此看不出本条是判出来的还是回落来的。

        **本路径落审计而非日志，判据是记录的消费者**（群体记忆 F07「降级记录按消费者分通道」）：
        结论直写的落点是调用方动作的直接结果，须可按 actor / target 检索并逐次回放。派生
        单元的判定在构建层，消费者是运维告警，落 ``WARNING`` 日志——见
        ``OrchestratingEvolver._route``。两条路径共用同一套 ``reason`` 词汇。

        **逐原因计数不可省。** 四类降级的处置完全不同：未装配是部署形态、判定器故障要查
        插件、条数不符是实现违约、落点越界是判定试图扩权。只报总数时说得出「有降级」，
        说不出该找谁。

        按原因聚合记一条，不逐条记：``coords`` 与候选集批内恒定，同一批的降级原因通常同源，
        逐条记只是把同一句话重复 N 遍。原样落点的条目不记——那是正常路径。
        """
        counted = degraded_reasons(decisions)
        if not counted:
            return
        self._log(
            identity,
            "add",
            ctx.fallback.space,
            target_scope=ctx.fallback,
            detail={
                "entry": "routing_degraded",
                "degraded": str(sum(counted.values())),
                "total": str(len(decisions)),
                "reasons": "; ".join(
                    f"{reason} x{count}" for reason, count in counted.most_common()
                ),
            },
        )

    def _batch_write_targets(
        self,
        entries: Sequence[tuple[int, BatchWriteItem]],
        security: RequestSecurityContext,
        coords: dict[str, str] | None,
    ) -> dict[int, tuple[Scope, dict[str, Any] | None] | Exception]:
        """批量入口的落点解析：显式 ``scope`` 的项逐项处理，其余整批一次判定。"""
        identity = self._resource_principal(security, Action.WRITE)
        resolved: dict[int, tuple[Scope, dict[str, Any] | None] | Exception] = {}
        routed: list[tuple[int, str, dict[str, Any] | None]] = []
        for index, item in entries:
            # 分流判据本身会拒绝两种落点声明形态（见 _routes_by_decision），拒绝逐项回传
            # 而不中止整批，与其余两类失败同一处置。coords 是批级的，逐项判据只差 scope。
            try:
                routes = self._routes_by_decision(item.scope, coords, item.system_metadata)
                if routes:
                    _reject_foreign_routed_scope(item.scope or Scope(), identity)
                else:
                    resolved[index] = self._explicit_scope_target(
                        item.scope, identity, item.system_metadata
                    )
            except Exception as exc:  # noqa: BLE001 —— 逐项回传，与判定路径同一处置
                resolved[index] = exc
                continue
            if routes:
                routed.append((index, item.content, item.system_metadata))
        resolved.update(self._routed_targets(routed, security, coords))
        return resolved

    @staticmethod
    def _batch_error_item(item: object) -> BatchWriteItem:
        if isinstance(item, BatchWriteItem):
            return item
        return BatchWriteItem(content="")

    @staticmethod
    def _merge_batch_tags(
        defaults: list[str] | None, item_tags: list[str] | None
    ) -> list[str] | None:
        if defaults is None and item_tags is None:
            return None
        merged: list[str] = []
        for tag in [*(defaults or []), *(item_tags or [])]:
            if tag not in merged:
                merged.append(tag)
        return merged

    @staticmethod
    def _batch_outcome(
        index: int,
        item: object,
        error: Exception,
        *,
        error_type: str | None = None,
        operation_id: str = "",
    ) -> BatchWriteOutcome:
        # 失败项按 S11 落四态里的 rejected；跳过项仍留空串（没执行，可原样重放）。
        return BatchWriteOutcome(
            index=index,
            item=WriteOpsMixin._batch_error_item(item),
            error=str(error),
            error_type=error_type or type(error).__name__,
            operation_id=operation_id,
            # 空串只表示「这一项没有带 continuity」；带接续的失败项落 rejected（S02/S11）。
            continuity_status=("rejected" if getattr(item, "continuity", None) is not None else ""),
        )

    def _normalize_batch_item(
        self,
        item: object,
        *,
        scope: Scope | None,
        source: Modality,
        tags: list[str] | None,
        system_metadata: dict[str, MetadataValueType] | None,
        user_metadata: dict[str, MetadataValueType] | None,
        occurred_at: datetime | None,
        event_time: datetime | None = None,
        stream_id: str,
    ) -> BatchWriteItem:
        """归一一项批量写入；逐项 ``scope`` 为 ``None`` 即沿用批级取值。

        两级都不给时归一结果为 ``None``，本处放行：判定请求是批级的，批级参数袋带 ``coords``
        时落点由判定给出，此时要求某一级给出 ``scope`` 是多余的。两级都不给又没请求判定的
        情形在调用处按 :meth:`_routes_by_decision` 分流时拒绝。
        """
        if not isinstance(item, BatchWriteItem):
            raise ValidationError("batch item must be BatchWriteItem")
        # source_ref 只允许接续内部写路径设置：公开入口能传进来就等于允许伪造来源定位。
        if item.source_ref:
            raise ValidationError("source_ref is reserved for internal continuity writes")
        _reject_invalid_content(item.content)
        target_scope = item.scope if item.scope is not None else scope
        if target_scope is not None and not isinstance(target_scope, Scope):
            raise ValidationError("batch item scope must be Scope")
        item_source = item.source if item.source is not None else source
        if not isinstance(item_source, Modality):
            raise ValidationError("batch item source must be Modality")
        if item.assets is not None and (
            not isinstance(item.assets, list)
            or any(not isinstance(asset, str) for asset in item.assets)
        ):
            raise ValidationError("batch item assets must be list[str]")
        for values, name in ((tags, "tags"), (item.tags, "item tags")):
            if values is not None and (
                not isinstance(values, list) or any(not isinstance(value, str) for value in values)
            ):
                raise ValidationError(f"batch {name} must be list[str]")
        if item.system_metadata is not None and not isinstance(item.system_metadata, dict):
            raise ValidationError("batch item system_metadata must be dict")
        if item.user_metadata is not None and not isinstance(item.user_metadata, dict):
            raise ValidationError("batch item user_metadata must be dict")
        if item.occurred_at is not None and not isinstance(item.occurred_at, datetime):
            raise ValidationError("batch item occurred_at must be datetime")
        _reject_invalid_event_time(item.event_time, name="batch item event_time")
        if item.system_metadata and COORDS_KEY in item.system_metadata:
            # 静默忽略的失效方向是「以为逐项坐标生效了、其实没有」，从调用侧看不出来。
            raise ValidationError(
                f"batch item 不得携带 {COORDS_KEY}：判定上下文每批只算一次，坐标取自批级参数袋"
            )
        item_system_metadata = dict(item.system_metadata or {})
        # merge_extract 是批级开关，单项上的同名键没有语义：剥离，既不参与合并判定，也不落盘。
        item_system_metadata.pop(MERGE_EXTRACT_KEY, None)
        merged_system_metadata = {
            **(system_metadata or {}),
            **item_system_metadata,
        }
        merged_user_metadata = {**(user_metadata or {}), **(item.user_metadata or {})}
        # 逐项校验而不是只校批级默认值：逐项的 system_metadata 同样是调用方入参。
        # 创建边界：创建期归属键（sync_created_by / sync_initial_digest）在此可写。
        _reject_kernel_system_metadata(merged_system_metadata, creation=True)
        _reject_route_tag_keys(merged_system_metadata, self._route_table.tag_keys)
        _reject_non_scalar_metadata(merged_system_metadata, field_name="system_metadata")
        _reject_non_scalar_metadata(merged_user_metadata, field_name="user_metadata")
        _validate_message_role(merged_system_metadata, continuity=item.continuity)
        if item.stream_id and not isinstance(item.stream_id, str):
            raise ValidationError("batch item stream_id must be str")
        if item.sequence is not None and not isinstance(item.sequence, int):
            raise ValidationError("batch item sequence must be int")
        if not isinstance(item.idempotency_key, str):
            raise ValidationError("batch item idempotency_key must be str")
        return BatchWriteItem(
            content=item.content,
            scope=target_scope,
            source=item_source,
            assets=list(item.assets) if item.assets is not None else None,
            tags=self._merge_batch_tags(tags, item.tags),
            system_metadata=merged_system_metadata or None,
            user_metadata=merged_user_metadata or None,
            occurred_at=item.occurred_at if item.occurred_at is not None else occurred_at,
            stream_id=item.stream_id or stream_id,
            sequence=item.sequence,
            idempotency_key=item.idempotency_key,
            event_time=item.event_time if item.event_time is not None else event_time,
            continuity=item.continuity,
        )

    def batch_add(
        self,
        items: list[BatchWriteItem],
        scope: Scope | None = None,
        source: Modality = Modality.TEXT,
        *,
        security: RequestSecurityContext,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        stream_id: str = "",
        continue_on_error: bool = True,
        event_time: datetime | None = None,
        operation_id: str | None = None,
    ) -> BatchWriteResult:
        return run_coro_sync(
            self.batch_add_async(
                items,
                scope,
                source,
                security=security,
                tags=tags,
                system_metadata=system_metadata,
                user_metadata=user_metadata,
                occurred_at=occurred_at,
                stream_id=stream_id,
                continue_on_error=continue_on_error,
                event_time=event_time,
                operation_id=operation_id,
            )
        )

    @privacy_operation
    async def batch_add_async(
        self,
        items: list[BatchWriteItem],
        scope: Scope | None = None,
        source: Modality = Modality.TEXT,
        *,
        security: RequestSecurityContext,
        tags: list[str] | None = None,
        system_metadata: dict[str, MetadataValueType] | None = None,
        user_metadata: dict[str, MetadataValueType] | None = None,
        occurred_at: datetime | None = None,
        stream_id: str = "",
        continue_on_error: bool = True,
        event_time: datetime | None = None,
        operation_id: str | None = None,
    ) -> BatchWriteResult:
        # 整批是同一次逻辑写入：同 ID 并发在入口就拒绝，不等到第一项落盘之后。
        with (
            self._receipt_claim(security.auth.actor, operation_id),
            self._bind_forget(security),
        ):
            return await self._batch_add_impl(
                items,
                scope,
                source,
                security=security,
                tags=tags,
                system_metadata=system_metadata,
                user_metadata=user_metadata,
                occurred_at=occurred_at,
                stream_id=stream_id,
                continue_on_error=continue_on_error,
                event_time=event_time,
                operation_id=operation_id,
            )

    async def _batch_add_impl(
        self,
        items: list[BatchWriteItem],
        scope: Scope | None,
        source: Modality,
        *,
        security: RequestSecurityContext,
        tags: list[str] | None,
        system_metadata: dict[str, MetadataValueType] | None,
        user_metadata: dict[str, MetadataValueType] | None,
        occurred_at: datetime | None,
        stream_id: str,
        continue_on_error: bool,
        event_time: datetime | None,
        operation_id: str | None,
    ) -> BatchWriteResult:
        identity = security.auth.actor
        if not isinstance(items, list) or not items:
            raise ValidationError("batch items must be a non-empty list")
        if scope is not None and not isinstance(scope, Scope):
            raise ValidationError("batch scope must be Scope")
        if not isinstance(source, Modality):
            raise ValidationError("batch source must be Modality")
        if tags is not None and (
            not isinstance(tags, list) or any(not isinstance(value, str) for value in tags)
        ):
            raise ValidationError("batch tags must be list[str]")
        if system_metadata is not None and not isinstance(system_metadata, dict):
            raise ValidationError("batch system_metadata must be dict")
        if user_metadata is not None and not isinstance(user_metadata, dict):
            raise ValidationError("batch user_metadata must be dict")
        if not isinstance(stream_id, str):
            raise ValidationError("batch stream_id must be str")
        if occurred_at is not None and not isinstance(occurred_at, datetime):
            raise ValidationError("batch occurred_at must be datetime")
        _reject_invalid_event_time(event_time, name="batch event_time")
        if operation_id:
            # 接续项各自带事件幂等键，再叠一层批级回执就是两套幂等事实；只收普通项。
            if any(getattr(item, "continuity", None) is not None for item in items):
                raise ValidationError(
                    "batch operation_id cannot be combined with continuity items"
                )
            # 只有要发回执时才摘要：没有 operation_id 的批量写入用不到它。
            content_digest = _batch_content_digest(items)
            existing = getattr(self, "_add_receipts", {}).get(
                _receipt_key(identity, operation_id)
            )
            if existing is not None:
                self._check_receipt_replay_scope(
                    security, identity, scope if scope is not None else Scope(), existing
                )
                if existing.batch_result is None:
                    # 回执表按主体 × operation_id 共用：单条写入占了的 ID 不能再给批量用。
                    raise ConflictError("operation_id was already used for a single write")
                return await self._replay_batch(security, existing, content_digest)
        # 坐标取自批级参数袋：判定上下文每批只算一次，逐项无处安放（逐项携带即拒绝，
        # 见 _normalize_batch_item）。同样须先于标量校验取出。
        coords, system_metadata = _take_coords(system_metadata, enabled=self._routing_enabled())
        merge_extract, system_metadata = _take_merge_extract(
            system_metadata, self._merge_extract_default
        )
        # 创建边界：创建期归属键（sync_created_by / sync_initial_digest）在此可写。
        _reject_kernel_system_metadata(system_metadata, creation=True)
        _reject_route_tag_keys(system_metadata, self._route_table.tag_keys)
        _reject_non_scalar_metadata(system_metadata, field_name="system_metadata")
        _reject_non_scalar_metadata(user_metadata, field_name="user_metadata")
        _validate_message_role(system_metadata)
        reject_kernel_coords(coords)
        self._require_trusted_context(
            security, _TrustedRequestTarget(Action.WRITE, "add", Scope(org=identity.org))
        )
        # T1：审计完整性预检必须早于 _batch_write_targets——后者通过
        # _route_context → _ensure_fallback_space 隐式创建空间（副作用），
        # 预检应在任何副作用之前拒绝。
        await self._run_blocking(_io_lane(), self._ensure_audit_integrity_healthy)

        outcomes: dict[int, BatchWriteOutcome] = {}
        # 批级回执的扁平输出：与单条回执同形，按落盘先后列出每个单元及是否本次新建。
        receipt_outputs: list[dict[str, object]] = []
        ready: list[tuple[int, BatchWriteItem]] = []
        seen_sequences: set[tuple[str, str, str, str, str, str, int]] = set()
        stopped_index: int | None = None

        pending_logs: list[tuple[int, tuple[Scope, str, Scope | None, str, dict[str, str]]]] = []

        def _stop_at(index: int) -> None:
            nonlocal stopped_index
            if stopped_index is None or index < stopped_index:
                stopped_index = index

        def _record_failure(
            index: int, raw_item: object, exc: Exception, *, operation_id: str = ""
        ) -> None:
            # 明确拒绝（含事件摘要冲突、引用缺失、鉴权失败）记为逐项 rejected；
            # 状态可原样重试的异常（后端不可用、搬迁中、限流）继续上抛，
            # 走 unknown / partial 恢复语义，不能被当成单条数据问题吞掉。
            if not (is_item_level_error(exc) or isinstance(exc, PolicyError)):
                raise exc
            outcomes[index] = self._batch_outcome(
                index,
                raw_item,
                exc,
                # 只认回执带下来的权威事件键；预检/鉴权阶段不重算，避免泄露绑定存在性。
                operation_id=operation_id,
            )
            error_scope = (
                raw_item.scope
                if isinstance(raw_item, BatchWriteItem) and isinstance(raw_item.scope, Scope)
                else scope
            )
            pending_logs.append(
                (
                    index,
                    (
                        identity,
                        "add",
                        error_scope,
                        "error",
                        {"error": str(exc), "error_type": type(exc).__name__},
                    ),
                )
            )

        try:
            # 第 1 遍：规范化。落点解析不在这一遍——space 为空的项要整批一次送判，逐项各判
            # 一次会使 Router「每批一次模型调用」的契约在批量入口整段失效（N 条即 N 次串行
            # 调用），候选空间集合的逐空间判权也跟着乘以批大小。
            normalized: list[tuple[int, BatchWriteItem]] = []
            for index, raw_item in enumerate(items):
                try:
                    normalized.append(
                        (
                            index,
                            self._normalize_batch_item(
                                raw_item,
                                scope=scope,
                                source=source,
                                tags=tags,
                                system_metadata=system_metadata,
                                user_metadata=user_metadata,
                                occurred_at=occurred_at,
                                event_time=event_time,
                                stream_id=stream_id,
                            ),
                        )
                    )
                except Exception as exc:
                    _record_failure(index, raw_item, exc)
                    if not continue_on_error:
                        stopped_index = index
                        break

            # 第 2 遍：落点解析（整批一次）与 sequence 去重。两者的次序不可换：去重键含 scope
            # 五维，落点未定时算不出。判定按写入路径生效、不按单条与批量入口区分。
            targets = await self._run_blocking(
                _llm_lane(), self._batch_write_targets, normalized, security, coords
            )
            for index, item in normalized:
                try:
                    outcome = targets.get(index)
                    if isinstance(outcome, Exception):
                        raise outcome
                    target, item_metadata = outcome
                    item = replace(item, scope=target, system_metadata=item_metadata or None)
                    if item.sequence is not None:
                        sequence_key = (
                            item.scope.org,
                            item.scope.space,
                            item.scope.user,
                            item.scope.agent,
                            item.scope.session,
                            item.stream_id,
                            item.sequence,
                        )
                        if sequence_key in seen_sequences:
                            raise ValidationError(
                                "duplicate sequence within the same scope and stream"
                            )
                        seen_sequences.add(sequence_key)
                    ready.append((index, item))
                except Exception as exc:
                    _record_failure(index, items[index], exc)
                    if not continue_on_error:
                        stopped_index = index
                        break

            authorized: list[tuple[int, BatchWriteItem, dict[str, str]]] = []
            for index, item in ready:
                if stopped_index is not None and index >= stopped_index:
                    break
                permission_tags = item.tags
                if self._privacy is not None and permission_tags is not None:
                    permission_tags = [self._privacy.preview(tag) for tag in permission_tags]
                permission_context = _write_permission_context(
                    item.scope, permission_tags, item.system_metadata
                )
                try:
                    auth = await self._run_blocking(
                        _io_lane(),
                        self._authorize_and_check,
                        security,
                        item.scope,
                        permission_context,
                        coords,
                        item.system_metadata,
                    )
                    authorized.append((index, item, auth))
                except (PermissionDeniedError, ValidationError, PolicyError) as exc:
                    # 不在这里补事件键：事件键要先查绑定，而「有绑定返回非空、没绑定返回空」
                    # 会让无权写入的调用方据此探测绑定是否存在。键只在写入路径（回执）里给。
                    outcomes[index] = self._batch_outcome(index, item, exc)
                    if not isinstance(exc, PermissionDeniedError):
                        pending_logs.append(
                            (
                                index,
                                (
                                    identity,
                                    "add",
                                    item.scope,
                                    "error",
                                    {"error": str(exc), "error_type": type(exc).__name__},
                                ),
                            )
                        )
                    if not continue_on_error:
                        stopped_index = index
                        break

            preflight_stop = stopped_index

            async def flush(run: list[tuple[int, BatchWriteItem, dict]]) -> None:
                if not run:
                    return
                if (
                    self.video_resources is not None
                    and any(item.source == Modality.VIDEO for _, item, _ in run)
                    and len(run) > 1
                ):
                    ordinary = []
                    for entry in run:
                        index = entry[0]
                        if stopped_index is not None and index >= stopped_index:
                            break
                        if entry[1].source == Modality.VIDEO:
                            await flush(ordinary)
                            ordinary = []
                            if stopped_index is None or index < stopped_index:
                                await flush([entry])
                        else:
                            ordinary.append(entry)
                    await flush(ordinary)
                    return
                archive = self.video_resources if run[0][1].source == Modality.VIDEO else None
                archive_id = None
                if archive is not None:
                    index, item, auth = run[0]
                    try:
                        content, archive_id = await self._run_blocking(
                            _io_lane(),
                            archive.prepare_native,
                            item.content,
                            item.scope,
                            self,
                            security,
                            item.system_metadata or {},
                        )
                        run = [(index, replace(item, content=content), auth)]
                    except Exception as exc:
                        outcomes[index] = self._batch_outcome(index, item, exc)
                        if not continue_on_error:
                            _stop_at(index)
                        return
                write_started = datetime.now(UTC)
                try:
                    remapped = await self._commands.batch_write_aligned(
                        [
                            replace(
                                item,
                                system_metadata=_with_author_marks(
                                    _with_producer_marks(item.system_metadata, security),
                                    self._resource_principal(security, Action.WRITE, item.scope),
                                ),
                            )
                            for _, item, _ in run
                        ],
                        [(index, item) for index, item, _ in run],
                        continue_on_error=continue_on_error,
                        merge_extract=merge_extract,
                    )
                except BaseException as error:
                    if archive_id is not None:
                        await self._finish_video_archive(
                            archive,
                            archive_id,
                            run[0][1].scope,
                            security,
                            error=error,
                        )
                    raise
                for engine_outcome, (index, item, auth) in zip(remapped, run):
                    if archive_id is not None:
                        await self._finish_video_archive(
                            archive,
                            archive_id,
                            item.scope,
                            security,
                            engine_outcome.units,
                            error=engine_outcome.error,
                        )
                    outcomes[index] = engine_outcome
                    # 去重命中会返回既有单元，无条件记 ``True`` 会把复用误报成新建（同单条）。
                    receipt_outputs.extend(
                        {
                            "unit_id": unit.id,
                            "created": _created_in_operation(unit, write_started),
                        }
                        for unit in engine_outcome.units
                    )
                    if engine_outcome.units:
                        # 批路径与 add 同处置：units 是回显给调用方的形态，瞬态键不越界。
                        engine_outcome.units = [
                            _strip_transient_metadata(unit) for unit in engine_outcome.units
                        ]
                    pending_logs.append(
                        (
                            index,
                            (
                                identity,
                                "add",
                                item.scope,
                                "allow" if not engine_outcome.error else "error",
                                {
                                    **auth,
                                    "error": engine_outcome.error,
                                    "error_type": engine_outcome.error_type,
                                },
                            ),
                        )
                    )
                    if engine_outcome.error and not continue_on_error:
                        _stop_at(index)

            run: list[tuple[int, BatchWriteItem, dict]] = []
            continuity_run: list[tuple[int, BatchWriteItem]] = []

            async def flush_ordinary() -> None:
                nonlocal run
                pending_run, run = run, []
                await flush(pending_run)

            async def flush_continuity() -> None:
                """One five-phase reliable write for a contiguous continuity run."""
                nonlocal continuity_run
                if not continuity_run:
                    return
                batch = continuity_run
                continuity_run = []
                resolved = {entry_index: entry for entry_index, entry in batch}
                results = await asyncio.to_thread(
                    self._continuity_batch,
                    batch,
                    security=security,
                    stop_on_error=not continue_on_error,
                )
                for index, result, operation_id in results:
                    # 用**已解析落点**的那份条目：调用方只传批次 Scope 时 items[index].scope
                    # 是 None，拿它算幂等键会在写入已经发生之后抛 AttributeError。
                    item = resolved.get(index, items[index])
                    if isinstance(result, _Skipped):
                        outcomes.setdefault(
                            index,
                            BatchWriteOutcome(
                                index=index,
                                item=self._batch_error_item(item),
                                error="skipped after previous item failed",
                                error_type="Skipped",
                            ),
                        )
                        if stopped_index is None:
                            _stop_at(index)
                        continue
                    if isinstance(result, WriteIncompleteError):
                        outcomes[index] = BatchWriteOutcome(
                            index=index,
                            item=item,
                            operation_id=result.operation_id,
                            continuity_status=result.status,
                            error=str(result),
                            error_type="WriteIncompleteError",
                        )
                        if not continue_on_error:
                            _stop_at(index)
                    elif isinstance(result, Exception):
                        _record_failure(index, item, result, operation_id=operation_id)
                        # 与普通项一致：continue_on_error=False 时任何领域错误都停批。
                        if not continue_on_error and isinstance(result, AgentMemoryError):
                            _stop_at(index)
                    else:
                        outcomes[index] = BatchWriteOutcome(
                            index=index,
                            item=item,
                            units=[_strip_transient_metadata(unit) for unit in result],
                            operation_id=self._continuity_operation_id(item.scope, item.continuity),
                            continuity_status="committed",
                        )
                    # 不要在这里提前 return：同一批里排在失败项**之前**的合法项，
                    # 其结果可能排在本条之后，提前退出会让它们的下标永远拿不到结果。

            for index, item, auth in sorted(authorized, key=lambda entry: entry[0]):
                # 写入阶段可以把预检停点提前，后续项不再进入写入。
                if stopped_index is not None and index >= stopped_index:
                    continue
                if item.continuity is not None:
                    # 先冲刷排在它前面的普通项，再累积接续项：副作用顺序与输入一致；
                    # 相邻接续项仍合成一次批处理，历史导入因此只有一次正文写入。
                    await flush_ordinary()
                    if stopped_index is not None and index >= stopped_index:
                        continue
                    continuity_run.append((index, item))
                    continue
                await flush_continuity()
                if stopped_index is not None and index >= stopped_index:
                    continue
                run.append((index, item, auth))
            await flush_continuity()
            await flush(run)

            if stopped_index is not None:
                for index in range(stopped_index + 1, len(items)):
                    # 预检停点及其后没有进入写入；只覆盖这些下标的预检错误。
                    if index in outcomes and (preflight_stop is None or index < preflight_stop):
                        continue
                    outcomes[index] = BatchWriteOutcome(
                        index=index,
                        item=self._batch_error_item(items[index]),
                        error="skipped after previous item failed",
                        error_type="Skipped",
                    )
                authorized = [entry for entry in authorized if entry[0] < stopped_index]

            if self._privacy is not None:
                for outcome in outcomes.values():
                    item = outcome.item
                    outcome.item = replace(
                        item,
                        content=self._privacy.preview_echo(item.content),
                        tags=self._privacy.preview_echo(item.tags),
                        system_metadata=self._privacy.preview_echo(item.system_metadata),
                        user_metadata=self._privacy.preview_echo(item.user_metadata),
                    )
                    outcome.error = self._privacy.preview_echo(outcome.error)
        finally:
            if not continue_on_error:
                # 预检先入队，但实际写入可能把停点提前；只记录最终未被跳过的结果。
                pending_logs.sort(key=lambda entry: entry[0])
            logs = []
            for index, log in pending_logs:
                if stopped_index is not None and index > stopped_index:
                    continue
                if outcomes[index].error_type == "Skipped":
                    continue
                logs.append(log)
            await self._run_blocking(_io_lane(), self._flush_audit_logs, logs)

        result = self._commands.collect_batch_result(outcomes, len(items))
        if operation_id:
            # 回执记的是首次的**实际结果**（含被拒项）；重放原样返回，不重试。
            # 结果与判权范围都存快照：调用方手里那份可变，缓存不能与之共享。
            receipt_scope = _batch_receipt_scope(scope, identity)
            self._record_receipt(
                identity,
                AddReceipt(
                    operation_id=operation_id,
                    scope=receipt_scope,
                    outputs=tuple(dict(output) for output in receipt_outputs),
                    committed_at=datetime.now(UTC),
                    content_digest=content_digest,
                    batch_result=_copy_batch_result(result),
                    write_scopes=_batch_write_scopes(result, receipt_scope),
                ),
            )
        return result
