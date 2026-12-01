"""Model bundle preflight checks transfer completeness before starting a Docker build."""

from pathlib import Path

import pytest

from deploy.docker.local.verify_models import MODEL_FILES, validate_model

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("model", MODEL_FILES)
def test_required_artifacts_and_partial_transfers(tmp_path: Path, model: str) -> None:
    directory = tmp_path / model
    directory.mkdir()
    for name in MODEL_FILES[model]:
        (directory / name).write_bytes(b"fixture")
    validate_model(tmp_path, model)

    partial = directory / "download.part"
    partial.touch()
    with pytest.raises(ValueError, match="incomplete"):
        validate_model(tmp_path, model)
    partial.unlink()

    weight = next(
        directory / name for name in MODEL_FILES[model] if name.endswith((".bin", ".safetensors"))
    )
    weight.write_text("version https://git-lfs.github.com/spec/v1\n")
    with pytest.raises(ValueError, match="Git LFS pointer"):
        validate_model(tmp_path, model)
    weight.unlink()
    with pytest.raises(ValueError, match="missing or empty"):
        validate_model(tmp_path, model)
