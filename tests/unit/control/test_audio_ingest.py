"""Operator recovery retains original identity and never overwrites partial files."""

import wave
from types import SimpleNamespace

import pytest

from jiuwen_memory.common.errors import ConflictError
from jiuwen_memory.common.type_def import Scope
from jiuwen_memory.common.type_def.audio_evidence import ledger_key
from jiuwen_memory.control.audio_ingest import AudioIngestService
from jiuwen_memory.storage.audio_evidence import AudioEvidenceStore
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore

pytestmark = pytest.mark.unit


def test_original_retention_is_explicit_and_disabled_by_default():
    from jiuwen_memory.common.errors import ValidationError

    evidence = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    assert AudioIngestService(evidence).retain_original is False
    assert AudioIngestService(evidence, retain_original=True).retain_original is True
    for invalid in ("false", "true", 0, 1, None):
        with pytest.raises(ValidationError):
            AudioIngestService(evidence, retain_original=invalid)


def test_missing_original_can_be_recovered_only_after_retiring_writer(tmp_path, monkeypatch):
    scope = Scope(org="audio")
    path = tmp_path / "memo.wav"
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b"\0\0" * 16000)
    evidence = AudioEvidenceStore(InMemoryKVStore(), media_limits={"allow_volatile": True})
    service = AudioIngestService(
        evidence,
        retain_original=True,
        local_media_roots=[dict(scope={"org": "audio"}, root=str(tmp_path))],
    )
    insert = evidence.fs.insert
    monkeypatch.setattr(
        evidence.fs, "insert", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("crash"))
    )
    with pytest.raises(RuntimeError):
        service.prepare(path.as_uri(), scope, "payload", path.as_uri())
    ledger = evidence.get(scope, ledger_key("payload"))
    with pytest.raises(ConflictError):
        service.prepare(path.as_uri(), scope, "payload", path.as_uri())
    monkeypatch.setattr(evidence.fs, "insert", insert)
    with pytest.raises(ConflictError):
        service.recover_preparation(scope, "payload", retired_token="wrong")
    service.recover_preparation(
        scope, "payload", retired_token=ledger["preparation"]["operation_token"]
    )
    service.prepare(path.as_uri(), scope, "payload", path.as_uri())
    latest, asset = evidence.published(scope, "payload", path.as_uri())
    assert latest["asset_id"] == ledger["asset_id"] and latest["analysis_id"]
    assert asset["sha256"] == ledger["preparation"]["sha256"]


def assembled(projection=None):
    """A minimal object satisfying every audio write-binding check."""
    from jiuwen_memory.common.type_def import Modality

    index = SimpleNamespace(audio_projection=lambda: projection, supports_audio_items=lambda: True)
    evolver = SimpleNamespace(
        structured_modalities=lambda: frozenset({Modality.AUDIO}),
        audio_ingest_index=lambda: index,
    )
    binding = SimpleNamespace(name="audio", evolver=evolver, index_builder=index)
    return SimpleNamespace(
        audio_ingest=SimpleNamespace(projection=projection),
        pipeline=SimpleNamespace(explicit_write_binding=lambda route: binding),
        _ingestor=SimpleNamespace(structured_modalities=lambda: frozenset({Modality.AUDIO})),
    ), binding


def test_audio_write_binding_accepts_only_a_fully_wired_pipeline():
    from jiuwen_memory.common.errors import UnsupportedCapabilityError, ValidationError
    from jiuwen_memory.control.engine import MemoryEngine

    engine, binding = assembled()
    assert MemoryEngine.audio_write_binding(engine) is binding

    def without_service(value):
        value.audio_ingest = None

    def without_route(value):
        def fake_explicit_write_binding(route):
            return None
        value.pipeline.explicit_write_binding = fake_explicit_write_binding

    def wrong_profile(value):
        def fake_explicit_write_binding(route):
            return SimpleNamespace(
                name='default', evolver=binding.evolver, index_builder=binding.index_builder,
            )
        value.pipeline.explicit_write_binding = fake_explicit_write_binding

    def text_only_evolver(value):
        def fake_structured_modalities():
            return frozenset()
        binding.evolver.structured_modalities = fake_structured_modalities

    def generic_dedup(value):
        def fake_audio_ingest_index():
            return None
        binding.evolver.audio_ingest_index = fake_audio_ingest_index

    def text_normalizer(value):
        # White-box fault injection and assertions of internal state.
        # pylint: disable=protected-access,huawei-protected-access
        def fake_structured_modalities():
            return frozenset()
        value._ingestor.structured_modalities = fake_structured_modalities

    for break_binding in (
        without_service,
        without_route,
        wrong_profile,
        text_only_evolver,
        generic_dedup,
        text_normalizer,
    ):
        engine, binding = assembled()
        break_binding(engine)
        with pytest.raises(UnsupportedCapabilityError):
            MemoryEngine.audio_write_binding(engine)

    engine, binding = assembled()
    engine.audio_ingest.projection = object()
    with pytest.raises(ValidationError):
        MemoryEngine.audio_write_binding(engine)
