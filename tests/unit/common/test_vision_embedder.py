"""Vision-space validation without downloading models or importing optional runtimes."""

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.vision_embedder import ClipVisionEmbedder, checked_vector

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "value", [[0.0, 0.0], [float("nan"), 1.0], [1.0], [True, 1.0], [1e308, 1e308]]
)
def test_invalid_visual_vectors_fail_closed(value):
    with pytest.raises(ValidationError):
        checked_vector(value, 2)


def test_visual_vectors_are_normalized():
    assert checked_vector([3.0, 4.0], 2) == [0.6, 0.8]


def test_model_revision_is_part_of_embedding_space():
    a = ClipVisionEmbedder("local-model", "revision-a", 512)
    b = ClipVisionEmbedder("local-model", "revision-b", 512)
    assert a.space() != b.space()
    assert a.dimension() == 512


@pytest.mark.parametrize(
    "path,revision,dimension", [("", "v1", 2), ("model", "", 2), ("model", "v1", 0)]
)
def test_incomplete_visual_configuration_is_rejected(path, revision, dimension):
    with pytest.raises(ValidationError):
        ClipVisionEmbedder(path, revision, dimension)


@pytest.mark.parametrize("pooled_output", [False, True])
def test_clip_adapter_uses_local_paired_features_and_shared_processor(monkeypatch, pooled_output):
    import io
    import sys
    from contextlib import nullcontext
    from types import SimpleNamespace

    from PIL import Image

    loads, inputs = [], []

    class Batch(dict):
        def to(self, device):
            assert device == "cpu"
            return self

    class Processor:
        @staticmethod
        def __call__(**kwargs):
            inputs.append(kwargs)
            if "images" in kwargs:
                assert kwargs["images"].mode == "RGB"
            return Batch(input_ids=SimpleNamespace(shape=(1, 4)))

    feature = SimpleNamespace(cpu=lambda: SimpleNamespace(tolist=lambda: [3.0, 4.0]))

    class Model:
        config = SimpleNamespace(
            projection_dim=2, text_config=SimpleNamespace(max_position_embeddings=77)
        )

        def to(self, device):
            return self

        def eval(self):
            return self

        @staticmethod
        def get_image_features(**kwargs):
            return SimpleNamespace(pooler_output=[feature]) if pooled_output else [feature]

        @staticmethod
        def get_text_features(**kwargs):
            return SimpleNamespace(pooler_output=[feature]) if pooled_output else [feature]

    def loader(value):
        def load(path, **kwargs):
            loads.append((path, kwargs))
            return value

        return SimpleNamespace(from_pretrained=load)

    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(inference_mode=nullcontext))
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(
            CLIPProcessor=loader(Processor()),
            CLIPModel=loader(Model()),
        ),
    )
    raw = io.BytesIO()
    Image.new("L", (10, 10), 128).save(raw, format="PNG")
    encoder = ClipVisionEmbedder("weights", "release-1", 2)
    assert encoder.image(raw.getvalue()) == encoder.text("gray square") == [0.6, 0.8]
    assert len(loads) == 2  # One model and one processor, reused across calls.
    assert all(args == {"revision": "release-1", "local_files_only": True} for _, args in loads)
    assert inputs[1]["text"] == ["gray square"]
    assert inputs[1]["truncation"] is False
