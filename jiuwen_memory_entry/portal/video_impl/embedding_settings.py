"""Host-scoped embedding settings, separate from video inference configuration."""

from pathlib import PurePosixPath

from jiuwen_memory.api import ValidationError


def validate_embedding(item, defaults, *, allow_hashing=False):
    fields = {"provider", "local_path", "dimension", "base_url", "model", "api_key", "no_auth"}
    if not isinstance(item, dict) or set(item) != fields:
        raise ValidationError("invalid embedding model fields")
    providers = ("openai", "bge_m3", "hashing") if allow_hashing else ("openai", "bge_m3")
    if item["provider"] not in providers:
        raise ValidationError("embedding provider or vector dimension is invalid")
    if (not isinstance(item["dimension"], int) or isinstance(item["dimension"], bool)) or item[
        "dimension"
    ] != defaults["dimension"]:
        raise ValidationError("embedding provider or vector dimension is invalid")
    if not isinstance(item["no_auth"], bool) or any(
        not isinstance(item[key], str) for key in fields - {"dimension", "no_auth"}
    ):
        raise ValidationError("embedding provider or vector dimension is invalid")
    if item["provider"] == "hashing":
        return {
            "provider": "hashing", "dimension": item["dimension"], "model": "hashing",
            "base_url": "", "local_path": "", "no_auth": True, "key_ref": None,
        }
    if item["provider"] == "bge_m3":
        path = PurePosixPath(item["local_path"].strip())
        if not path.is_relative_to("/models-local") or path == PurePosixPath("/models-local"):
            raise ValidationError("local embedding model must be inside /models-local")
        if ".." in path.parts or any(ord(char) < 32 for char in str(path)):
            raise ValidationError("local embedding model must be inside /models-local")
        if "\\" in str(path):
            raise ValidationError("local embedding model must be inside /models-local")
        return {
            "provider": "bge_m3",
            "local_path": str(path),
            "dimension": item["dimension"],
            "model": path.name,
            "base_url": "",
            "no_auth": True,
            "key_ref": None,
        }
    return None  # Remote URL, name and credential validation uses the shared model path.
