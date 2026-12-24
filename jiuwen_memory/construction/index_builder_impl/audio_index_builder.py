"""Audio identity binding for the shared evidence item commit protocol."""

from jiuwen_memory.common.type_def.audio_evidence import ledger_key
from jiuwen_memory.construction.evidence_item_index import EvidenceItemIndexBuilder
from jiuwen_memory.construction.index_builder import IndexBuilderProducer
from jiuwen_memory.storage.audio_evidence import AudioEvidenceStore
from jiuwen_memory.storage.store_manager import StoreManagerProducer, resolve_name


class AudioIndexBuilder(EvidenceItemIndexBuilder):
    modality = "audio"
    ledger_key = staticmethod(ledger_key)
    preserve_corrections = True

    def audio_projection(self):
        return self.projection

    def supports_audio_items(self):
        return True


@IndexBuilderProducer.register("audio_evidence")
def _build(config):
    manager = StoreManagerProducer.resolve(config)
    return AudioIndexBuilder(
        IndexBuilderProducer.dep(config, "delegate", default="hybrid"),
        AudioEvidenceStore(
            manager.kv(resolve_name(config, "kv_store")),
            media_limits=config.ctx.globals.get("audio_media_limits", {}),
        ),
    )
