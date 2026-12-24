# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Deprecated SDK ingest jobs; request-local write signals also serve direct add."""

from __future__ import annotations

import hashlib
from abc import abstractmethod
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from itertools import groupby
from threading import Event

from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.ingest_cancellation import (
    IngestCancelled as IngestCancelled,
)
from jiuwen_memory.common.ingest_cancellation import (
    check_ingest_cancelled as check_ingest_cancelled,
)
from jiuwen_memory.common.ingest_cancellation import (
    ingest_before_memory_commit,
    ingest_on_memory_created,
)
from jiuwen_memory.common.type_def import MemoryUnit, Scope
from jiuwen_memory.common.type_def.memory_codec import dumps

from .base import ControlOperator
from .types import DeleteSelector, MemoryListResult

INGEST_JOB_PREFIX = "ing_"
IngestTask = Callable[[], list[MemoryUnit]]


@dataclass
class IngestCancellation:
    requested: Event
    write_started: bool = False
    unit_ids: tuple[str, ...] = ()
    scope: Scope | None = None


# Private execution context: never supplied through metadata or public write arguments.
ingest_cancellation: ContextVar[IngestCancellation | None] = ContextVar(
    "ingest_cancellation", default=None
)


@dataclass
class DialogueForgetSelector(DeleteSelector):
    """仅用于授权对话遗忘。除正文外，锁定模型选中时的归属、状态与来源等整条快照。"""

    snapshots: dict[str, bytes] = field(default_factory=dict, repr=False)

    @classmethod
    def for_targets(cls, scope: Scope, targets: list[MemoryUnit]) -> DialogueForgetSelector:
        digests = {}
        for unit in targets:
            digests[unit.id] = hashlib.sha256(unit.content.encode("utf-8")).hexdigest()
        return cls(
            scope=scope,
            unit_ids=list(digests),
            expected_digests=digests,
            snapshots={unit.id: dumps(unit) for unit in targets},
        )


@dataclass(frozen=True)
class ForgetAccess:
    """请求内绑定到一个 Scope 的授权操作，控制层不持有身份或鉴权器。"""

    recent: Callable[[int], MemoryListResult]
    search_ids: Callable[[str, int], list[str]]
    get: Callable[[str], MemoryUnit]
    delete: Callable[[DialogueForgetSelector, Callable[[], None]], list[str]]


ingest_forget: ContextVar[Callable[[Scope], ForgetAccess] | None] = ContextVar(
    "ingest_forget", default=None
)


def begin_ingest_write() -> None:
    try:
        check_ingest_cancelled()
    except IngestCancelled as exc:
        exc.before_memory_commit = True
        raise
    state = ingest_cancellation.get()
    if state is not None:
        state.write_started = True


def record_ingest_units(units: list[MemoryUnit]) -> None:
    if ingest_cancellation.get() is not None:
        for scope, group in groupby(units, key=lambda unit: unit.scope):
            record_ingest_ids(scope, [unit.id for unit in group])


def record_ingest_ids(scope: Scope | None, unit_ids: list[str]) -> None:
    state = ingest_cancellation.get()
    if state is None or not unit_ids:
        return
    # 路由可能改变派生记忆的落点。外域写入仍阻止重放，但不能公开在原任务的 ID 列表。
    state.write_started = True
    if state.scope is None or scope == state.scope:
        state.unit_ids = tuple(dict.fromkeys((*state.unit_ids, *unit_ids)))


@contextmanager
def capture_ingest_receipts(*, grouped: bool = False) -> Iterator[dict[str, bool]]:
    """按本次提取的回执记录每个 ID 是否在任务域新建，供仅返回 ID 的插件回读。"""
    created_locally: dict[str, bool] = {}
    state = ingest_cancellation.get()
    if state is None:
        yield created_locally
        return

    def record(scope: Scope, unit_ids: list[str]) -> None:
        local = state.scope is None or scope == state.scope
        for uid in unit_ids:
            created_locally[uid] = local or created_locally.get(uid, False)
        record_ingest_ids(scope, unit_ids)

    boundary = ingest_before_memory_commit.set(begin_ingest_write) if grouped else None
    token = ingest_on_memory_created.set(record)
    try:
        yield created_locally
    finally:
        ingest_on_memory_created.reset(token)
        if boundary is not None:
            ingest_before_memory_commit.reset(boundary)


@dataclass(frozen=True)
class IngestJob:
    id: str
    payload_id: str
    source_ref: str
    scope: Scope
    status: str
    created_at: datetime
    updated_at: datetime
    unit_ids: tuple[str, ...] = ()
    error: str = ""
    cancel_requested: bool = False
    partial_write: bool = False
    retry_requires_reconciliation: bool = False


@dataclass(frozen=True)
class IngestSubmission:
    job: IngestJob
    reused: bool


class IngestJobProducer(Factory):
    """Factory for long-running ingest job controllers."""

    TOP_NAME = "ingest_job"


class IngestJobController(ControlOperator):
    """Queue, persist and query long-running ingest jobs."""

    @abstractmethod
    def submit(
        self,
        *,
        payload_id: str,
        source_ref: str,
        scope: Scope,
        task: IngestTask,
    ) -> IngestSubmission:
        """Submit or reuse an ingest job."""

    @abstractmethod
    def status(self, job_id: str, *, scope: Scope) -> IngestJob:
        """Return a job only when it belongs to the requested scope."""

    @abstractmethod
    def cancel(self, job_id: str, *, scope: Scope) -> None:
        """Request cooperative cancellation; terminal jobs are unchanged."""

    @abstractmethod
    def close(self, *, wait: bool = True) -> None:
        """停止接收新任务；wait=True 等待全部已提交任务及其状态写入完成。

        wait=False 仅发出停机请求，不代表任务结束；之后的 wait=True 必须仍能等待。
        重复调用幂等，不取消已提交任务。
        """
