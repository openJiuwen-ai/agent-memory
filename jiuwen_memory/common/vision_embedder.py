"""Image/text encoders with an explicit, versioned shared embedding space."""

import io
import math
from abc import abstractmethod
from threading import RLock

from jiuwen_memory.common.base import Plugin, PluginType
from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.factory.factory import Factory


class VisionEmbedderProducer(Factory):
    TOP_NAME = "vision_embedder"


class VisionEmbedder(Plugin):
    @abstractmethod
    def space(self) -> str:
        """Immutable model/preprocessor revision identity."""

    @abstractmethod
    def dimension(self) -> int:
        raise NotImplementedError

    @abstractmethod
    def image(self, data: bytes) -> list[float]:
        raise NotImplementedError

    @abstractmethod
    def text(self, text: str) -> list[float]:
        raise NotImplementedError


def checked_vector(value, dimension):
    if (
        not isinstance(value, list)
        or len(value) != dimension
        or any(type(x) not in (int, float) or not math.isfinite(x) for x in value)
    ):
        raise ValidationError("invalid vision embedding dimension or values")
    norm = math.sqrt(sum(x * x for x in value))
    if norm == 0 or not math.isfinite(norm):
        raise ValidationError("zero or overflowing vision embedding")
    return [float(x / norm) for x in value]


class ClipVisionEmbedder(VisionEmbedder):
    def __init__(self, model_path: str, revision: str, dimension: int, device="cpu"):
        if not model_path or not revision or dimension <= 0:
            raise ValidationError("vision encoder requires model_path, revision and dimension")
        self.model_path, self.revision = model_path, revision
        self._dimension, self.device = dimension, device
        self._model = self._processor = None
        self._lock = RLock()

    def plugin_type(self):
        return PluginType.EMBEDDER

    def space(self):
        return f"clip:{self.model_path}:{self.revision}:exif-rgb-v1"

    def dimension(self):
        return self._dimension

    def _load(self):
        if self._model is None:
            from transformers import CLIPModel, CLIPProcessor

            self._processor = CLIPProcessor.from_pretrained(
                self.model_path,
                revision=self.revision,
                local_files_only=True,
            )
            model = (
                CLIPModel.from_pretrained(
                    self.model_path,
                    revision=self.revision,
                    local_files_only=True,
                )
                .to(self.device)
                .eval()
            )
            if model.config.projection_dim != self._dimension:
                raise ValidationError("CLIP projection dimension differs from configuration")
            self._model = model

    def health(self):
        with self._lock:
            self._load()

    def _encode(self, *, data=None, text=None):
        import torch
        from PIL import Image, ImageOps

        with self._lock, torch.inference_mode():
            self._load()
            if data is not None:
                with Image.open(io.BytesIO(data)) as original:
                    image = ImageOps.exif_transpose(original).convert("RGB")
                    inputs = self._processor(images=image, return_tensors="pt").to(self.device)
                features = self._model.get_image_features(**inputs)
            else:
                inputs = self._processor(
                    text=[text], return_tensors="pt", padding=True, truncation=False
                ).to(self.device)
                limit = self._model.config.text_config.max_position_embeddings
                if inputs["input_ids"].shape[-1] > limit:
                    raise ValidationError("visual text query exceeds encoder token budget")
                features = self._model.get_text_features(**inputs)
            # Transformers 5 returns projected pooled outputs; 4 returns a tensor.
            projected = getattr(features, "pooler_output", features)
            return checked_vector(projected[0].cpu().tolist(), self.dimension())

    def image(self, data):
        return self._encode(data=data)

    def text(self, text):
        return self._encode(text=text)


@VisionEmbedderProducer.register("clip")
def _build(config):
    return ClipVisionEmbedder(
        str(config.get("model_path", "")),
        str(config.get("revision", "")),
        int(config.get("dimension", 512)),
        str(config.get("device", "cpu")),
    )
