# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Replaceable operations for authorized ordinary-memory Dreaming."""

from abc import ABC, abstractmethod
from collections.abc import Callable

from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.type_def import CandidateGroup, MemoryUnit, Scope
from jiuwen_memory.storage.security import StorageAccessContext

from .evolver import EvolveResult


class MemoryConsolidationProducer(Factory):
    TOP_NAME = "memory_consolidation"


class LongTermSummaryProducer(Factory):
    TOP_NAME = "long_term_summary"


class MemoryConsolidationOperator(ABC):
    # Existing operators can keep the original consolidate_units signature.
    supports_deferred_progress = False

    @abstractmethod
    def consolidate_units(
        self, scope: Scope, buckets: list[Scope], document: str | None,
        matches: Callable[[MemoryUnit], bool], authorize_read: Callable[[MemoryUnit], bool],
        authorize_write: Callable[[MemoryUnit, bool], None], check_cancelled: Callable[[], None],
        access: StorageAccessContext, groups: list[CandidateGroup] | None, *,
        collective: tuple[str, str] | None = None, result: EvolveResult,
        replay_personal: bool = False,
    ) -> EvolveResult:
        """Report committed changes. Opt-in operators accept a run ExitStack for progress."""


class LongTermSummaryOperator(ABC):
    @abstractmethod
    def summarize_documents(
        self, scope: Scope, buckets: list[Scope], document: str | None,
        matches: Callable[[MemoryUnit], bool], authorize_read: Callable[[MemoryUnit], bool],
        check_cancelled: Callable[[], None], access: StorageAccessContext, *,
        authorize_publish: Callable[[], None], on_publish: Callable[[str], None],
    ) -> list[str]:
        """Report each committed publication before checking cancellation again."""

    @abstractmethod
    def read(
        self, scope: Scope, source: str, authorize_read: Callable[[MemoryUnit], bool],
        access: StorageAccessContext,
    ) -> dict[str, str]:
        """Read a summary whose evidence is still current and authorized."""
