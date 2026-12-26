"""Review regressions for configured image plugins, channels and CAS maintenance."""
import asyncio
from copy import deepcopy
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest
from PIL import Image

from jiuwen_memory.api import Modality, Scope, assemble_runtime
from jiuwen_memory.api.memory_api_impl.assembly import _register_all
from jiuwen_memory.common.errors import ConflictError, PermissionDeniedError, ValidationError
from jiuwen_memory.common.llm.base import LlmProducer
from jiuwen_memory.common.vision_embedder import VisionEmbedderProducer
from jiuwen_memory.construction.extractor import ExtractorProducer
from jiuwen_memory.construction.extractor_impl.image_memory_extractor import ImageMemoryExtractor
from jiuwen_memory.construction.image_revision import ImageRevisionPort
from jiuwen_memory.retrieval.types import (
    DisclosureLevel,
    RetrievalQuery,
    RetrievalResult,
    RetrievedItem,
)
from jiuwen_memory.storage.types import IndexWriteMode
from tests.integration.ingest.test_image_revision_pipeline import (
    Encoder,
    Vlm,
    image_configuration,
    security_for,
)
from tests.support.whitebox import private

pytestmark = pytest.mark.integration


@pytest.fixture(params=["agent", "in_memory", "cloud"])
def image_case(tmp_path, request):
    _register_all()
    scope = Scope(org="review", user="owner")
    path = tmp_path / "review.png"
    Image.new("RGB", (16, 16), "red").save(path)
    with LlmProducer.registration_scope(), VisionEmbedderProducer.registration_scope():
        LlmProducer.register("image_fixture")(lambda _config: Vlm())
        VisionEmbedderProducer.register("image_fixture")(lambda _config: Encoder())
        config = image_configuration(tmp_path, scope, request.param, False)
        runtime = assemble_runtime(config=config)
        try:
            api = runtime.api
            yield api, security_for(api, scope), scope, path, private(api, "_engine")
        finally:
            runtime.close()


def test_visual_port_is_independent_of_native_retriever(image_case, monkeypatch):
    api, _security, scope, _path, engine = image_case
    calls = []

    class Port(ImageRevisionPort):
        def prepare_image_snapshot(self, payload):
            return payload

        def original(self, unit, expected_revision, *, preview=False):
            return b"original"

        def recall(self, actual_scope, query, *, original):
            assert actual_scope == scope
            calls.append(query)
            return RetrievalResult()

    builder = private(engine, "_index")
    monkeypatch.setattr(type(builder), "image_revision_port", lambda self: Port())
    pipelines = private(engine, "_retrieval_pipelines")
    monkeypatch.setattr(pipelines, "retrieve", lambda *args: pytest.fail("native channel invoked"))
    result = asyncio.run(engine.recall(scope, RetrievalQuery(
        text="red", extensions={"image_recall": "visual"},
    )))
    assert result.items == [] and len(calls) == 1
    assert not hasattr(Port(), "projection")


def test_hybrid_uri_executes_text_and_visual_channels(image_case, monkeypatch):
    api, security, scope, path, engine = image_case
    unit, = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    builder = private(engine, "_index")
    calls = []
    original_recall = builder.projection.recall

    def record(*args, **kwargs):
        calls.append((kwargs["visual"], kwargs.get("original")))
        return original_recall(*args, **kwargs)

    monkeypatch.setattr(builder.projection, "recall", record)
    query = RetrievalQuery(text="red", extensions={
        "image_recall": "hybrid", "image_query_uri": path.as_uri(),
    })
    result = asyncio.run(engine.recall(scope, query))
    assert unit.id in [item.unit_id for item in result.items]
    assert [visual for visual, raw in calls] == [False, True]
    assert calls[0][1] is None and calls[1][1] is not None


def test_image_rebuild_recovers_both_spaces_preserving_metadata(image_case, monkeypatch):
    api, security, scope, path, engine = image_case
    unit, = api.add(path.as_uri(), scope, Modality.IMAGE, security=security,
                    user_metadata={"note": "keep"})
    builder = private(engine, "_index")
    monkeypatch.setattr(builder.vision, "space", lambda: "new-vision")
    monkeypatch.setattr(builder.embedder, "space", lambda: "new-text")
    query = RetrievalQuery(text="red", extensions={"image_recall": "hybrid"})
    with pytest.raises(ValidationError, match="space changed"):
        asyncio.run(engine.recall(scope, query))
    old_revision = unit.system_metadata["media_revision"]
    builder.rebuild()
    found = asyncio.run(engine.recall(scope, query))
    assert unit.id in [item.unit_id for item in found.items]
    updated = api.get(unit.id, scope, security=security)
    assert updated.system_metadata["media_revision"] != old_revision
    assert updated.user_metadata == {"note": "keep"}
    assert updated.lifecycle == unit.lifecycle
    assert updated.content == unit.content


def test_image_delete_checks_expected_revision_and_tombstones_do_not_count(image_case):
    api, security, scope, path, engine = image_case
    unit, = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    builder = private(engine, "_index")
    stale = deepcopy(unit)
    stale.system_metadata["media_revision"] = "stale"
    with pytest.raises(ConflictError):
        builder.media.delete(stale)
    assert len(builder.media.active_records(scope, 1)) == 1
    builder.media.delete(unit)
    builder.media.delete(unit)
    assert builder.media.active_records(scope, 0) == []
    with pytest.raises(ConflictError, match="deleted"):
        api.add(path.as_uri(), scope, Modality.IMAGE, security=security)


def test_image_mode_capability_matches_build_behavior(image_case):
    api, security, scope, path, engine = image_case
    unit, = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    builder = private(engine, "_index")
    for mode in IndexWriteMode:
        supported = mode in builder.supported_write_modes_for("build", Modality.IMAGE)
        if not supported:
            with pytest.raises(ValidationError, match="complete revision"):
                builder.build([unit], mode=mode)
    assert builder.supported_write_modes_for("update", Modality.IMAGE) == set(IndexWriteMode)


def test_shared_disclosure_cap_and_final_ranking():
    from jiuwen_memory.retrieval.image_results import bound_image_budget, fuse_images

    first = RetrievedItem(unit_id="a", score=1, abstract="a" * 40, overview="b" * 40,
                          content="c" * 80, level=DisclosureLevel.L2)
    second = RetrievedItem(unit_id="b", score=1, abstract="d" * 40, overview="e" * 40,
                           content="f" * 80, level=DisclosureLevel.L2)
    result = fuse_images(RetrievalResult(items=[first]), RetrievalResult(items=[second, first]), 5)
    bounded = bound_image_budget(result, 12, adaptive=True)
    assert len({item.unit_id for item in bounded.items}) == len(bounded.items)
    assert sum(len(item.abstract) + len(item.overview) + len(item.content)
               for item in bounded.items) <= 48
    assert bounded.items[0].level == DisclosureLevel.L0
    assert bounded.items[1].level == DisclosureLevel.L0
    generous = bound_image_budget(result, 80, adaptive=True)
    assert generous.items[0].level == DisclosureLevel.L2
    assert generous.items[1].level == DisclosureLevel.L1


@pytest.mark.parametrize("compatible", [True, False])
def test_configured_third_party_image_extractor_runs(tmp_path, compatible):
    _register_all()
    scope = Scope(org="extractor-review", user="owner")
    path = tmp_path / "image.png"
    Image.new("RGB", (16, 16), "red").save(path)
    calls = []

    class CustomExtractor(ImageMemoryExtractor):
        def structured_modalities(self):
            return super().structured_modalities() if compatible else frozenset()

        def extract(self, units, *, context=None):
            calls.append(len(units))
            result = super().extract(units, context=context)
            result[0].segments[0].content = "Custom extractor whole image output"
            return result

    with (LlmProducer.registration_scope(), VisionEmbedderProducer.registration_scope(),
          ExtractorProducer.registration_scope()):
        LlmProducer.register("image_fixture")(lambda _config: Vlm())
        VisionEmbedderProducer.register("image_fixture")(lambda _config: Encoder())
        ExtractorProducer.register("custom_image_review")(lambda _config: CustomExtractor())
        config = image_configuration(tmp_path, scope, "agent", False)
        config["extractor"] = {"review": {"target": "custom_image_review"}}
        config["constructor"]["default"]["params"]["extractor"] = "review"
        if not compatible:
            with pytest.raises(ValidationError, match="structured IMAGE"):
                assemble_runtime(config=config)
            assert calls == []
            return
        runtime = assemble_runtime(config=config)
        try:
            unit, = runtime.api.add(path.as_uri(), scope, Modality.IMAGE,
                                    security=security_for(runtime.api, scope))
            assert unit.content == "Custom extractor whole image output"
            assert calls == [1]
        finally:
            runtime.close()


def test_default_visual_port_does_not_use_native_parser_or_text_embedder(image_case, monkeypatch):
    api, security, scope, path, engine = image_case
    unit, = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    builder = private(engine, "_index")
    monkeypatch.setattr(builder.query_parser, "parse", lambda *args: pytest.fail("text parser"))
    monkeypatch.setattr(builder.embedder, "embed_query", lambda *args: pytest.fail("text embedder"))
    result = asyncio.run(engine.recall(scope, RetrievalQuery(
        text="red sign", extensions={"image_recall": "visual"},
    )))
    assert unit.id in [item.unit_id for item in result.items]


def test_failed_rebuild_preserves_revision_and_can_retry(image_case, monkeypatch):
    api, security, scope, path, engine = image_case
    unit, = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    builder = private(engine, "_index")
    original_image = builder.vision.image
    monkeypatch.setattr(builder.vision, "space", lambda: "next-visual")

    def unavailable(_raw):
        raise RuntimeError("encoder unavailable")

    monkeypatch.setattr(builder.vision, "image", unavailable)
    with pytest.raises(RuntimeError):
        builder.rebuild()
    current = api.get(unit.id, scope, security=security)
    assert current.system_metadata["media_revision"] == unit.system_metadata["media_revision"]
    monkeypatch.setattr(builder.vision, "image", original_image)
    builder.rebuild()
    assert api.get(unit.id, scope, security=security).content == unit.content


def test_missing_image_port_capability_fails_explicitly():
    from jiuwen_memory.construction.image_revision import require_image_port

    with pytest.raises(ValidationError, match="ImageRevisionPort"):
        require_image_port(SimpleNamespace())


@pytest.mark.parametrize("mode", list(IndexWriteMode))
def test_image_update_modes_execute_revision_write(image_case, mode):
    api, security, scope, path, engine = image_case
    unit, = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    builder = private(engine, "_index")
    previous = unit.system_metadata["media_revision"]
    builder.update([unit], mode=mode)
    assert unit.system_metadata["media_revision"] != previous
    assert api.get(unit.id, scope, security=security).content == unit.content


def test_rebuild_cas_does_not_overwrite_concurrent_edit(image_case, monkeypatch):
    api, security, scope, path, engine = image_case
    unit, = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    builder = private(engine, "_index")
    encode = builder.vision.image
    saved = []

    def concurrent(raw):
        edited = api.get(unit.id, scope, security=security)
        edited.tags = ["concurrent-edit"]
        builder.update([edited])
        saved.append(edited.system_metadata["media_revision"])
        return encode(raw)

    monkeypatch.setattr(builder.vision, "image", concurrent)
    with pytest.raises(ConflictError):
        builder.rebuild()
    current = api.get(unit.id, scope, security=security)
    assert current.tags == ["concurrent-edit"]
    assert current.system_metadata["media_revision"] == saved[0]


@pytest.mark.parametrize("text", ["red", ""])
def test_hybrid_inputs_and_admission_before_models(image_case, monkeypatch, text, tmp_path_factory):
    api, security, scope, path, engine = image_case
    unit, = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    result = asyncio.run(engine.recall(scope, RetrievalQuery(text=text, extensions={
        "image_recall": "hybrid", "image_query_uri": path.as_uri(),
    })))
    assert unit.id in [item.unit_id for item in result.items]
    monkeypatch.setattr(private(engine, "_retrieval_pipelines"), "retrieve",
                        lambda *args: pytest.fail("native invoked before admission"))
    outside = tmp_path_factory.mktemp("not-approved") / "image.png"
    outside.write_bytes(path.read_bytes())
    with pytest.raises(PermissionDeniedError, match="outside the configured import scope"):
        asyncio.run(engine.recall(scope, RetrievalQuery(text="red", extensions={
            "image_recall": "hybrid", "image_query_uri": outside.as_uri(),
        })))


def test_legacy_missing_text_space_requires_real_rebuild(image_case):
    import json

    api, security, scope, path, engine = image_case
    unit, = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    builder = private(engine, "_index")
    # Publish a valid old-format attachment, rather than corrupting an immutable blob.
    expected, _ = builder.media.snapshot(scope, unit.source_ref)
    from jiuwen_memory.common.type_def.image_evidence import ImageInput

    original = path.read_bytes()
    import hashlib

    trusted = ImageInput(
        original, "image/png", hashlib.sha256(original).hexdigest(), unit.source_ref,
    )
    current = builder.media.publish(unit, trusted, expected, text_vector=[1.0] *
        builder.embedder.dimension(), image_vector=builder.vision.image(original),
        vector_space=builder.vision.space(), force_revision=True, preserve_previous=False)
    analysis = PurePosixPath(current.assets[0]).with_name("analysis")
    attachment = json.loads(builder.media.read_blob(scope, str(analysis)))
    assert attachment.get("text_vector_space") is None
    query = RetrievalQuery(text="red", extensions={"image_recall": "hybrid"})
    with pytest.raises(ValidationError, match="text embedding space changed"):
        asyncio.run(engine.recall(scope, query))
    builder.rebuild()
    assert current.id in [item.unit_id for item in asyncio.run(engine.recall(scope, query)).items]


@pytest.mark.parametrize("mode", ["native", "visual", "hybrid"])
def test_image_hierarchy_filters_are_not_lost(image_case, mode):
    from jiuwen_memory.common.type_def.hierarchy import HierarchyKind, HierarchyRole

    api, security, scope, path, engine = image_case
    api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    result = asyncio.run(engine.recall(scope, RetrievalQuery(
        text="red", hierarchy_kind=HierarchyKind.TOPIC, hierarchy_role=HierarchyRole.NODE,
        extensions={"image_recall": mode},
    )))
    assert result.items == [], "unstructured images cannot satisfy a hierarchy filter"


def test_optional_image_capacity_failure_preserves_native_result(image_case, monkeypatch):
    api, security, scope, path, engine = image_case
    api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    builder = private(engine, "_index")
    builder.projection.max_candidates = 0
    native = RetrievalResult(items=[RetrievedItem(unit_id="native-text", score=1)])
    monkeypatch.setattr(private(engine, "_retrieval_pipelines"), "retrieve",
                        lambda *args: native)
    result = asyncio.run(engine.recall(scope, RetrievalQuery(text="red")))
    assert [item.unit_id for item in result.items] == ["native-text"]
    assert result.errors[-1].source == "image"
    assert result.errors[-1].error_type == "ValidationError"
    with pytest.raises(ValidationError, match="capacity"):
        asyncio.run(engine.recall(scope, RetrievalQuery(
            text="red", extensions={"image_recall": "visual"},
        )))


def test_image_capacity_applies_after_filters(image_case):
    from jiuwen_memory.common.type_def.filter import FilterClause, FilterOp

    api, security, scope, path, engine = image_case
    api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    builder = private(engine, "_index")
    builder.projection.max_candidates = 0
    query = RetrievalQuery(text="red", filters=FilterClause("tags", FilterOp.CONTAINS, "unmatched"),
                           extensions={"image_recall": "visual"})
    assert asyncio.run(engine.recall(scope, query)).items == []


@pytest.mark.parametrize("mode", ["native", "visual", "hybrid"])
def test_image_hierarchy_span_and_role_are_applied(image_case, mode):
    from datetime import UTC, datetime, timedelta

    from jiuwen_memory.common.type_def.hierarchy import HierarchyKind, HierarchyRef, HierarchyRole

    api, security, scope, path, engine = image_case
    unit, = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    unit.hierarchy = HierarchyRef(kind=HierarchyKind.TIME, role=HierarchyRole.SNAPSHOT,
                                  span_start=start, span_end=start + timedelta(hours=1))
    private(engine, "_index").update([unit])
    options = dict(text="red", hierarchy_kind=HierarchyKind.TIME,
                   hierarchy_role=HierarchyRole.SNAPSHOT, extensions={"image_recall": mode})
    within = RetrievalQuery(**options, span_start=start, span_end=start + timedelta(minutes=1))
    assert unit.id in [item.unit_id for item in asyncio.run(engine.recall(scope, within)).items]
    outside = RetrievalQuery(**options, span_start=start + timedelta(days=1),
                             span_end=start + timedelta(days=2))
    assert asyncio.run(engine.recall(scope, outside)).items == []


@pytest.mark.parametrize("mode", ["native", "visual", "hybrid"])
def test_single_token_budget_does_not_become_invalid_zero(image_case, mode):
    api, security, scope, path, engine = image_case
    api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    result = asyncio.run(engine.recall(scope, RetrievalQuery(
        text="red", max_tokens=1, disclosure=DisclosureLevel.ADAPTIVE,
        extensions={"image_recall": mode},
    )))
    assert sum(len(item.abstract or "") + len(item.overview or "") + len(item.content or "")
               for item in result.items) <= 4


def test_explicit_native_pipeline_preserves_its_own_disclosure_contract(image_case, monkeypatch):
    api, security, scope, path, engine = image_case
    api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
    expected = RetrievalResult(items=[RetrievedItem(unit_id="native", score=1, content="custom")])
    received = []

    def retrieve(_scope, query, binding):
        received.append(query.max_tokens)
        return expected

    monkeypatch.setattr(private(engine, "_retrieval_pipelines"), "retrieve", retrieve)
    pipeline = engine.retrieval_pipeline_names()[0]
    result = asyncio.run(engine.recall(scope, RetrievalQuery(
        text="red", max_tokens=10, pipeline=pipeline,
    )))
    assert result is expected
    assert received == [10]
