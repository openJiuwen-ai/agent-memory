#!/usr/bin/env python3
"""Build an offline Compose bundle on a connected machine of the target architecture."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
SOURCE_MOUNTS = {"/app/jiuwen_memory", "/app/jiuwen_memory_entry"}


def installation_guide(profile: str) -> str:
    storage = (
        "POSTGRES_PASSWORD"
        if profile == "postgres"
        else "MINIO_ROOT_USER 和 MINIO_ROOT_PASSWORD"
    )
    models = "LLM_API_KEY"
    if profile != "local":
        models += "、MODEL_API_TOKEN、EMBEDDER_BASE_URL 和 RERANKER_BASE_URL"
    return (
        "在匹配 images.json 架构的主机上，在此目录执行以下命令。\n\n"
        "```sh\nsha256sum -c SHA256SUMS\ndocker load -i images.tar\n"
        "cp .env.example .env\nchmod 600 .env\n"
        "# 在 .env 填写 AGENT_MEMORY_ROOT_API_KEY 和 GOVERNANCE_VOLUME_REFERENCE。\n"
        f"# 填写 {storage}，复用已有存储卷时使用其原有凭据。\n"
        f"# 填写 {models}。\n"
        "docker compose -f compose.yml config --quiet\n"
        "docker compose -f compose.yml up -d --no-build --pull never --wait\n"
        "curl -fsS http://127.0.0.1:8137/readyz\n```\n"
        "根密钥用于签发和撤销主体密钥。业务调用使用签发的 USER 密钥访问该主体的范围。\n"
        "校验和用于检查传输完整性。安装前应通过发布方的可信渠道核对清单。\n"
    )


def package(profile: str, output: Path) -> None:
    executable = shutil.which("docker")
    if executable is None:
        raise FileNotFoundError("docker is required to package the images")
    docker_cli = os.path.abspath(executable)

    def docker(*args):
        return subprocess.check_output([docker_cli, *args], text=True).strip()

    source = ROOT / "deploy/docker" / profile
    base = yaml.safe_load((source / "docker-compose.yml").read_text())
    if profile == "local":
        subprocess.run(
            [sys.executable, str(source / "verify_models.py"), str(source.parent / "models")],
            check=True,
        )
    if output.exists():
        raise ValueError("choose a new output directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        stage = Path(tmp) / "bundle"
        stage.mkdir()
        app = base["services"]["agent-memory"]
        spec = app.pop("build")
        dockerfile = ROOT / spec["dockerfile"]
        context = (source / spec["context"]).resolve()
        image_id = docker("build", "-q", "-f", str(dockerfile), str(context))
        app["image"] = f"agent-memory-{profile}:{image_id.removeprefix('sha256:')}"
        docker("tag", image_id, app["image"])
        manifest = {}
        images = []
        for name, service in base["services"].items():
            ref = service["image"]
            if name == "minio":
                ref = os.environ.get("MINIO_IMAGE") or ref.removeprefix(
                    "${MINIO_IMAGE:-"
                ).removesuffix("}")
                service["image"] = ref
            if subprocess.run(
                [docker_cli, "image", "inspect", ref],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode:
                docker("pull", ref)
            info = json.loads(docker("image", "inspect", ref))[0]
            source_image = ref
            if "@" in ref:
                # docker load restores tags; a registry digest alone may be lost in transit.
                ref = f"agent-memory-{name}:{info['Id'].removeprefix('sha256:')}"
                docker("tag", source_image, ref)
                service["image"] = ref
            manifest[name] = {
                "image": ref,
                "id": info["Id"],
                "platform": f"{info['Os']}/{info['Architecture']}",
            }
            if source_image != ref:
                manifest[name]["source_image"] = source_image
            images.append(ref)
            service["pull_policy"] = "never"
            mounts = []
            for mount in service.get("volumes", []):
                origin, target, *mode = mount.split(":")
                if origin in base["volumes"]:
                    mounts.append(mount)
                    continue
                if name == "agent-memory" and target in SOURCE_MOUNTS:
                    continue
                path = (source / origin).resolve()
                if origin == "./config.yml":
                    destination = stage / "config.yml"
                elif profile == "postgres" and origin == "../../../scripts/pg_schema.sql":
                    destination = stage / "pg_schema.sql"
                elif profile == "local" and origin == "../models":
                    destination = stage / "models"
                else:
                    raise ValueError(f"unhandled bind mount in {name}: {origin}")
                if path.is_dir():
                    destination.mkdir()
                    for model in ("bge-m3", "bge-reranker-v2-m3"):
                        shutil.copytree(
                            path / model,
                            destination / model,
                            ignore=shutil.ignore_patterns(".git", ".cache", "__pycache__"),
                        )
                else:
                    shutil.copyfile(path, destination)
                mounts.append(":".join([f"./{destination.name}", target, *mode]))
            if mounts:
                service["volumes"] = mounts
        if len({item["platform"] for item in manifest.values()}) != 1:
            raise ValueError("images must match the target OS and architecture")
        docker("save", "-o", str(stage / "images.tar"), *images)
        (stage / "compose.yml").write_text(yaml.safe_dump(base, sort_keys=False))
        shutil.copyfile(source / ".env.example", stage / ".env.example")
        (stage / "images.json").write_text(json.dumps(manifest, indent=2) + "\n")
        (stage / "INSTALL.md").write_text(installation_guide(profile), encoding="utf-8")
        with (stage / "SHA256SUMS").open("x") as sums:
            for path in sorted(stage.rglob("*")):
                if path.is_file() and path.name != "SHA256SUMS":
                    with path.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    sums.write(f"{digest}  {path.relative_to(stage)}\n")
        stage.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("online", "local", "postgres"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    package(args.profile, args.output.resolve())
