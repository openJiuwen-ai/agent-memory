# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contract for merging one batch of evidence into a Markdown profile."""

from abc import abstractmethod
from collections.abc import Sequence

from jiuwen_memory.common.factory.factory import Factory

from .base import ConstructionOperator, OperatorType


class ProfileMergeProducer(Factory):
    """Resolve named and inline profile merge strategies."""

    TOP_NAME = "profile_merge"


class ProfileMerge(ConstructionOperator):
    """Produce a complete profile body from an authorized batch."""

    def operator_type(self) -> OperatorType:
        return OperatorType.PROFILE_MERGE

    def health(self) -> None:
        """The merge strategy has no state to check by default."""

    def needs_refresh(self, current_profile: str) -> bool:
        """Return whether an existing body needs a format update without new evidence."""
        return False

    @abstractmethod
    def merge(self, current_profile: str, new_memories: Sequence[str]) -> str:
        """Return the complete Markdown body for the caller to validate and publish."""
