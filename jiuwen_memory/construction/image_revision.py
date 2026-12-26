"""Public whole-image revision port; no builder implementation attributes escape."""
from abc import ABC, abstractmethod

from jiuwen_memory.common.type_def import MemoryUnit, RawPayload, Scope
from jiuwen_memory.retrieval.types import RetrievalQuery, RetrievalResult


class ImageRevisionPort(ABC):
    @abstractmethod
    def prepare_image_snapshot(self, payload: RawPayload) -> RawPayload:
        """Bind the trusted input to an authorized active revision snapshot."""

    @abstractmethod
    def recall(
        self, scope: Scope, query: RetrievalQuery, *, original: bytes | None,
    ) -> RetrievalResult:
        """Recall, filter, fuse and disclose whole images within one query budget."""

    @abstractmethod
    def original(self, unit: MemoryUnit, expected_revision: str, *, preview: bool = False) -> bytes:
        """Read only bytes matching the authorized body's revision."""


def require_image_port(port):
    from jiuwen_memory.common.errors import ValidationError

    if port is not None and not isinstance(port, ImageRevisionPort):
        raise ValidationError("image_revision_port must implement ImageRevisionPort")
    return port
