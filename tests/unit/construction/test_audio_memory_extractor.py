"""Bounded transcript windows, item budgets and stable semantic identities."""

import json

import pytest

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.llm.base import LLM
from jiuwen_memory.common.type_def import MemoryUnit, Modality, Scope, Segment
from jiuwen_memory.common.type_def.audio_evidence import (
    AUDIO_KEYS,
    AUDIO_SCHEMA,
    analysis_key,
    ledger_key,
)
from jiuwen_memory.construction.extractor_impl.audio_memory_extractor import AudioMemoryExtractor
from jiuwen_memory.control.audio_ingest import run_audio_submission
from jiuwen_memory.storage.audio_evidence import AudioEvidenceStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from tests.unit.storage.test_audio_evidence import prepared

pytestmark = pytest.mark.unit
SCOPE = Scope(org="audio-extractor")


class SemanticFixture(LLM):
    """Replies from the window it was given; records every model call."""

    def __init__(self, transform=None):
        self.calls, self.transform, self.window = [], transform, None

    def plugin_type(self):
        return PluginType.LLM

    def health(self):
        return None

    def chat(self, messages, **options):
        content = messages[-1].content
        self.calls.append(content)
        try:
            payload = json.loads(content)
        except json.JSONDecodeError:
            payload = {"utterances": self.window}  # correction prompt keeps the last window
        self.window = payload.get("utterances", self.window)
        items = self._answer(payload)
        return json.dumps({"items": self.transform(items) if self.transform else items})

    @staticmethod
    def _answer(payload):
        if "merge_same_topics" in payload:
            unique = {}
            for item in payload["merge_same_topics"]:
                unique.setdefault(item["content"], item)
            return list(unique.values())
        utterances = payload["utterances"]
        return [
            {
                "audio_item_id": "item",
                "kind": "fact",
                "content": "发言者表示：" + utterances[0]["text"][:8],
                "evidence_spans": [
                    {
                        "start_ms": min(u["start_ms"] for u in utterances),
                        "end_ms": max(u["end_ms"] for u in utterances),
                        "utterance_ids": [u["utterance_id"] for u in utterances],
                    }
                ],
            }
        ]


def transcript_with(count, text="迁移将在周五前完成并复核"):
    utterances = [
        dict(
            utterance_id=f"utt_{index:06d}",
            start_ms=index * 3000,
            end_ms=index * 3000 + 3000,
            text=text,
            speaker_id=None,
        )
        for index in range(count)
    ]
    duration = count * 3000
    return dict(
        record_type="audio_transcript",
        schema_version=1,
        asset_id="asset",
        analysis_id="v1",
        timeline=dict(
            unit="ms",
            origin="original_audio_start",
            duration_ms=duration,
            time_precision_ms=1000,
        ),
        coverage=dict(state="completed", processed_ranges=[[0, duration]], failed_ranges=[]),
        utterances=utterances,
        sound_events=[],
        raw_asr=[],
    )


def published(store, scope, attachment):
    ledger = prepared(store, scope)
    attachment["analysis_id"] = ledger["analysis_id"]
    receipt = store.publish(
        scope,
        "payload",
        ledger["analysis_id"],
        ledger["analysis_publication"]["operation_token"],
        "transcript",
        attachment,
        limit=16777216,
    )
    envelope = dict(
        schema=AUDIO_SCHEMA,
        payload_id="payload",
        asset_id="asset",
        analysis_id=ledger["analysis_id"],
        **receipt,
    )
    source = MemoryUnit(
        id="source",
        scope=scope,
        segments=[Segment(content=json.dumps(envelope), source=Modality.AUDIO)],
        source_ref="file:///memo.wav",
    )
    return source, receipt


def extract(memory_extractor, source):
    scope, payload_id, source_ref = source.scope, "payload", source.source_ref
    return run_audio_submission(
        lambda: memory_extractor.extract([source]), scope, payload_id, source_ref,
    )


def analysis_id(store):
    return store.get(SCOPE, ledger_key("payload"))["analysis_id"]


def extractor(store, llm, **limits):
    return AudioMemoryExtractor(store, llm, **limits)


def test_single_window_yields_one_stable_unit_with_time_evidence():
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    llm = SemanticFixture()
    source, receipt = published(store, SCOPE, transcript_with(2))
    units = extract(extractor(store, llm), source)

    assert len(units) == 1 and len(llm.calls) == 1
    unit = units[0]
    assert unit.content == "发言者表示：迁移将在周五前完"
    assert unit.source == Modality.AUDIO and unit.provenance == ["source"]
    assert unit.assets == [], "unretained evidence must not invent an original asset"
    assert unit.system_metadata["pipeline"] == "audio"
    assert unit.system_metadata["audio_evidence_ref"].endswith("#/items/0")
    assert (unit.system_metadata["audio_start_ms"], unit.system_metadata["audio_end_ms"]) == (
        0,
        6000,
    )
    item = store.get(SCOPE, ledger_key("payload"))["items"][0]
    assert unit.id == item["unit_id"] and item["commit_state"] == "pending"
    record = store.get(SCOPE, analysis_key("asset", analysis_id(store)))
    assert record["analysis_state"] == "completed"
    assert (record["transcript_ref"], record["transcript_sha256"]) == (
        receipt["transcript_ref"],
        receipt["transcript_sha256"],
    )

    # A retry reuses the published semantics: no model call and the same reserved identity.
    again = extract(extractor(store, SemanticFixture()), source)
    assert [u.id for u in again] == [unit.id]


def test_long_recording_merges_windows_instead_of_one_unit_per_chunk():
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    source, _ = published(store, SCOPE, transcript_with(12))
    llm = SemanticFixture()
    extractor_ = extractor(store, llm, max_window_chars=700)
    windows = extractor_._windows(transcript_with(12)["utterances"])
    assert len(windows) >= 3

    units = extract(extractor_, source)

    assert len(llm.calls) == len(windows) + 1, "each window plus one consolidation call"
    assert json.loads(llm.calls[-1]).keys() == {"merge_same_topics"}
    assert len(units) == 1


def test_overlong_utterance_is_split_with_kept_source_mapping():
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    llm = SemanticFixture()
    text = "很长的单句发言" * 200
    source, _ = published(store, SCOPE, transcript_with(1, text=text))

    units = extract(extractor(store, llm, max_window_chars=600), source)

    assert len(llm.calls) > 2
    assert len(units) == 1
    assert units[0].system_metadata["audio_end_ms"] == 3000


def test_window_budget_fails_before_any_model_call():
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    llm = SemanticFixture()
    source, _ = published(store, SCOPE, transcript_with(6))
    extractor_ = extractor(store, llm, max_window_chars=500, max_windows=1)

    with pytest.raises(ValidationError, match="window budget"):
        extract(extractor_, source)
    assert llm.calls == [], "budgets are rejected, never processing only the first half"


def test_item_budget_is_rejected_without_truncation():
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    llm = SemanticFixture(transform=lambda items: items * 3)
    source, _ = published(store, SCOPE, transcript_with(1))

    with pytest.raises(ValidationError):
        extract(extractor(store, llm, max_items=2), source)
    record = store.get(SCOPE, analysis_key("asset", analysis_id(store)))
    assert record["analysis_state"] == "transcript_ready", "transcript stays published"


def test_invalid_evidence_gets_one_correction_then_fails():
    def unknown(items):
        items[0]["evidence_spans"][0]["utterance_ids"] = ["missing"]
        return items

    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    llm = SemanticFixture(transform=unknown)
    source, _ = published(store, SCOPE, transcript_with(1))

    with pytest.raises(ValidationError):
        extract(extractor(store, llm), source)
    assert len(llm.calls) == 2, "first call plus exactly one correction"
    assert store.get(SCOPE, ledger_key("payload"))["items"] == []


def test_silence_publishes_empty_semantics_without_memories():
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    llm = SemanticFixture(transform=lambda items: [])
    source, _ = published(store, SCOPE, transcript_with(1))

    assert extract(extractor(store, llm), source) == []
    record = store.get(SCOPE, analysis_key("asset", analysis_id(store)))
    assert record["analysis_state"] == "completed" and record["semantic_ref"]
    assert store.cached(SCOPE, "payload", "semantic", limit=2097152)["items"] == []


def test_non_audio_and_derived_sources_are_ignored():
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    llm = SemanticFixture()
    source, _ = published(store, SCOPE, transcript_with(1))
    derived = MemoryUnit(
        id="derived",
        scope=SCOPE,
        segments=[Segment(content=source.content, source=Modality.AUDIO)],
        provenance=["source"],
    )
    text = MemoryUnit(id="text", scope=SCOPE, segments=[Segment(content="转录文字")])

    assert extract(extractor(store, llm), derived) == []
    assert extract(extractor(store, llm), text) == []
    assert llm.calls == []


def test_kernel_audio_keys_are_never_inherited_from_the_source():
    store = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    source, _ = published(store, SCOPE, transcript_with(1))
    source.system_metadata["audio_item_id"] = "forged"
    source.system_metadata["audio_start_ms"] = 999

    unit = extract(extractor(store, SemanticFixture()), source)[0]

    assert unit.system_metadata["audio_item_id"] == "item_0000"
    assert unit.system_metadata["audio_start_ms"] == 0
    assert AUDIO_KEYS >= {"audio_item_id", "audio_start_ms"}
