# White-box regression tests exercise internal recovery and failure paths.
# pylint: disable=protected-access
"""Hot video configuration pins running jobs and never publishes failed saves."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jiuwen_memory.common.normalizer.normalizer_impl.video_model_runtime import (
    VideoModelState,
    embedding_configured,
)
from jiuwen_memory.config.context import AssemblyContext, RawSpec

pytestmark = pytest.mark.unit


def test_video_model_generations_retire_only_after_their_last_job():
    initial = (Mock(), Mock())
    state = VideoModelState(*initial)
    first, second = (Mock(), Mock()), (Mock(), Mock())
    state.publish(first)
    with state.lease() as running:
        state.publish(second)
        assert running is first and state.current is second
        first[0].close.assert_not_called()
        with state.lease() as new_job:
            assert new_job is second
    first[0].close.assert_called_once()
    initial[0].close.assert_not_called()
    state.close()
    second[0].close.assert_called_once()


@pytest.mark.parametrize(
    "spec,ready",
    [
        (None, False),
        (RawSpec("noop"), False),
        (RawSpec("openai", {"embedder_model": "unconfigured"}), False),
        (
            RawSpec(
                "openai", {"embedder_model": "embed", "embedder_base_url": "https://e.test/v1"}
            ),
            True,
        ),
        (RawSpec("bge_m3"), True),
        (RawSpec("openai", {"embedder_api_key": "test-key"}), True),
        (RawSpec("openai"), False),
        (RawSpec("hashing"), True),
    ],
)
def test_embedding_configuration_gate(spec, ready):
    context = AssemblyContext(namespaces={"embedder": {"default": spec}} if spec else {})
    assert embedding_configured(context) is ready


def test_video_normalizer_rejects_missing_embedding_before_processing():
    from jiuwen_memory.common.errors import ValidationError
    from jiuwen_memory.common.normalizer.normalizer_impl.video_normalizer import VideoNormalizer

    backend = Mock()
    normalizer = VideoNormalizer(backend=backend, embedding_ready=False)
    with pytest.raises(ValidationError, match="Embedding"):
        normalizer.normalize(SimpleNamespace())
    backend.assert_not_called()


def test_hot_update_does_not_construct_a_detached_normalizer(monkeypatch):
    from jiuwen_memory.common.errors import ValidationError
    from jiuwen_memory.common.normalizer.base import NormalizerProducer
    from jiuwen_memory.common.normalizer.normalizer_impl.video_model_runtime import (
        VideoModelUpdates,
    )

    context = AssemblyContext(
        namespaces={
            "normalizer": {
                "default": RawSpec("video", new_instance=True),
            }
        }
    )
    build = Mock(side_effect=AssertionError("must not create a detached instance"))
    monkeypatch.setattr(NormalizerProducer, "build_named", build)
    with pytest.raises(ValidationError, match="shared video route"):
        VideoModelUpdates(context).prepare({}, allow_deferred=True)
    build.assert_not_called()


def test_running_video_keeps_its_model_snapshot_after_update():
    from threading import Event, Thread

    from jiuwen_memory.common.normalizer.normalizer_impl.video_normalizer import VideoNormalizer
    from jiuwen_memory.common.type_def import Modality, RawPayload, Scope

    started, release = Event(), Event()
    observed = {}

    def process(payload):
        if payload.id == "old":
            started.set()
            assert release.wait(5)
        observed[payload.id] = normalizer._video_snapshot.get()
        return [], []

    old, new = (Mock(), Mock()), (Mock(), Mock())
    normalizer = VideoNormalizer(vlm_port=old[0], asr_port=old[1], backend=process)

    def payload(name):
        return RawPayload(id=name, scope=Scope(user="u"), modality=Modality.VIDEO)

    worker = Thread(target=lambda: normalizer.normalize(payload("old")))
    worker.start()
    try:
        assert started.wait(5)
        normalizer.model_state.publish(new)
        normalizer.normalize(payload("new"))
    finally:
        release.set()
        worker.join(timeout=5)
    assert observed == {"old": old, "new": new}
    normalizer.model_state.close()


def test_shutdown_waits_for_pending_model_publication(monkeypatch):
    from threading import Event, Thread

    from jiuwen_memory.common.errors import ValidationError
    from jiuwen_memory.common.llm.base import LlmProducer
    from jiuwen_memory.common.normalizer.base import NormalizerProducer
    from jiuwen_memory.common.normalizer.normalizer_impl.video_asr import VideoAsrProducer
    from jiuwen_memory.common.normalizer.normalizer_impl.video_model_runtime import (
        VideoModelUpdates,
    )

    state = VideoModelState(Mock(), Mock())
    target = Mock(model_state=state)
    route = SimpleNamespace(video_targets=lambda: (target,))
    context = AssemblyContext(namespaces={"normalizer": {"default": RawSpec("video")}})
    monkeypatch.setattr(NormalizerProducer, "get_cached", lambda *a, **kw: route)
    vision, asr = Mock(), Mock()
    monkeypatch.setattr(LlmProducer, "build", lambda *a: vision)
    monkeypatch.setattr(VideoAsrProducer, "build", lambda *a: asr)
    updates = VideoModelUpdates(context)
    values = {
        name: {"base_url": "https://test/v1", "model": name, "api_key": ""}
        for name in ("vision", "asr")
    }
    publication = updates.prepare(values)
    started, stopped = Event(), Event()

    def shutdown():
        started.set()
        updates.close()
        stopped.set()

    worker = Thread(target=shutdown)
    worker.start()
    try:
        assert started.wait(5)
        assert not stopped.wait(0.05), "close must wait for commit/publication or abort"
        publication.publish()
    finally:
        publication.close()
        worker.join(timeout=5)
    assert stopped.is_set()
    vision.close.assert_called_once()
    asr.close.assert_called_once()
    with pytest.raises(ValidationError, match="closed"):
        updates.prepare(values)
    with pytest.raises(ValidationError, match="closed"):
        state.publish((Mock(), Mock()))


def test_disabling_models_blocks_new_leases_but_preserves_running_jobs():
    from jiuwen_memory.common.errors import ValidationError

    ports = (Mock(), Mock())
    state = VideoModelState(*ports)
    with state.lease() as running:
        state.set_enabled((False, True))
        assert running == ports
        with pytest.raises(ValidationError, match="disabled"):
            with state.lease():
                pytest.fail("disabled videos must not reach models")
        ports[0].close.assert_not_called()
    state.set_enabled((True, True))
    with state.lease() as restored:
        assert restored == ports


def test_runtime_restores_flags_and_toggles_without_building_clients(monkeypatch):
    from jiuwen_memory.common.errors import ValidationError
    from jiuwen_memory.common.normalizer.base import NormalizerProducer
    from jiuwen_memory.common.normalizer.normalizer_impl.video_model_runtime import (
        VideoModelUpdates,
    )

    state = VideoModelState(Mock(), Mock())
    target = Mock(model_state=state)
    route = SimpleNamespace(video_targets=lambda: (target,))
    context = AssemblyContext(namespaces={"normalizer": {"default": RawSpec("video")}})
    monkeypatch.setattr(NormalizerProducer, "get_cached", lambda *args, **kwargs: route)
    updates = VideoModelUpdates(context)
    values = {"vision": {"enabled": False}, "asr": {"enabled": True}}
    updates.configure_enabled(values)
    assert updates.available and not updates.enabled["vision"]
    with pytest.raises(ValidationError, match="disabled"):
        updates.check_enabled()
    prepared = updates.prepare_enabled({"vision": {"enabled": True}})
    assert not updates.enabled["vision"], "preparation must not enable before CAS commit"
    prepared.publish()
    updates.check_enabled()
    with state.lease() as ports:
        assert ports == state.current
