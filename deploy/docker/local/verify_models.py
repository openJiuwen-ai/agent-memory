"""Validate the two local BGE model directories used by the Docker profile."""

import argparse
from pathlib import Path

MODEL_FILES = {
    "bge-m3": (
        "config.json",
        "tokenizer.json",
        "pytorch_model.bin",
        "colbert_linear.pt",
        "sparse_linear.pt",
    ),
    "bge-reranker-v2-m3": ("config.json", "tokenizer.json", "model.safetensors"),
}


def validate_model(root: Path, model: str) -> None:
    directory = root / model
    for name in MODEL_FILES[model]:
        path = directory / name
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"model file missing or empty: {path}")
        with path.open("rb") as stream:
            if stream.read(128).startswith(b"version https://git-lfs.github.com/spec/"):
                raise ValueError(f"model file is a Git LFS pointer: {path}")
    for path in directory.rglob("*"):
        if path.name.endswith((".part", ".incomplete")):
            raise ValueError(f"model download is incomplete: {path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models_dir", type=Path)
    parser.add_argument("model", nargs="?", choices=tuple(MODEL_FILES))
    args = parser.parse_args()
    try:
        for model in (args.model,) if args.model else MODEL_FILES:
            validate_model(args.models_dir, model)
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
