"""Validate supported inputs and retain classification without masking trusted processing."""

from jiuwen_memory.common.security.privacy.base import PrivacyProtection
from jiuwen_memory.common.type_def import MemoryUnit, Modality, RawPayload
from jiuwen_memory.ingest.ingestor import Ingestor


class PrivacyIngestor(Ingestor):
    def structured_modalities(self):
        return self._delegate.structured_modalities()

    def __init__(
        self, delegate: Ingestor, privacy: PrivacyProtection, *, allow_media: bool = False,
    ) -> None:
        self._delegate, self._privacy = delegate, privacy
        self._allow_media = allow_media

    def operator_type(self):
        return self._delegate.operator_type()

    def configure_image_snapshot(self, reader):
        self._delegate.configure_image_snapshot(reader)

    def prepare_image_query(self, payload):
        return self._delegate.prepare_image_query(payload)

    def health(self) -> None:
        self._privacy.health()
        self._delegate.health()

    def ingest(self, payloads: list[RawPayload]) -> list[MemoryUnit]:
        with self._privacy.staging_scope(retain_on_success=True):
            classified = [
                payload
                if self._allow_media and payload.modality == Modality.VIDEO
                else self._privacy.ingress(payload)
                for payload in payloads
            ]
            units = self._delegate.ingest(classified)
            for unit in units:
                self._privacy.inherit_classification(unit, classified)
            return units
