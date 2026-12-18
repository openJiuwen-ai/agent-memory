#!/usr/bin/env python3
"""Build the MinIO release used by the Milvus profiles and export its source receipt."""

import argparse
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

UPSTREAM = "https://github.com/minio/minio.git"
TAG = "RELEASE.2023-03-20T20-16-18Z"
TAG_OBJECT = "a002f2b376e783f5309adc5996afc7769ba357cc"
COMMIT = "05444a0f6af8389b9bb85280fc31337c556d4300"
GO_VERSION = "go1.20.14"
BASE = "alpine@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf"


def executable(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise FileNotFoundError(f"{name} is required to build the MinIO image")
    return os.path.abspath(path)


def command(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def build(output: Path, repository: str) -> None:
    if output.exists():
        raise ValueError("choose a new output directory")
    output.parent.mkdir(parents=True, exist_ok=True)
    docker = executable("docker")
    git = executable("git")
    go = executable("go")
    arch = command(docker, "version", "--format", "{{.Server.Arch}}")
    if arch not in {"arm64", "amd64"}:
        raise ValueError(f"unsupported Docker architecture: {arch}")
    platform = f"linux/{arch}"
    env = dict(os.environ, GOTOOLCHAIN=GO_VERSION, GOWORK="off", GOFLAGS="-mod=readonly")
    if command(go, "env", "GOVERSION", env=env) != GO_VERSION:
        raise ValueError(f"install {GO_VERSION} or use Go 1.21+ toolchain selection")
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        work = Path(temp)
        src, context, receipt = work / "src", work / "image", work / "receipt"
        context.mkdir()
        receipt.mkdir()
        subprocess.run(
            [git, "clone", "--depth", "1", "--branch", TAG, repository, str(src)], check=True
        )
        if command(git, "rev-parse", TAG, cwd=src) != TAG_OBJECT or (
            command(git, "rev-parse", "HEAD", cwd=src) != COMMIT
        ):
            raise ValueError("MinIO source does not match the pinned upstream tag and commit")
        flags = command(
            go,
            "run",
            "buildscripts/gen-ldflags.go",
            "2023-03-20T20:16:18Z",
            cwd=src,
            env=dict(env, MINIO_RELEASE="RELEASE", GOPATH="", GOROOT=""),
        )
        binary = context / "minio"
        subprocess.run(
            [
                go,
                "build",
                "-tags",
                "kqueue",
                "-trimpath",
                "-ldflags",
                flags,
                "-o",
                str(binary),
                ".",
            ],
            cwd=src,
            env=dict(env, GOOS="linux", GOARCH=arch, CGO_ENABLED="0"),
            check=True,
        )
        for name in ("LICENSE", "CREDITS"):
            shutil.copy2(src / name, context / name)
            shutil.copy2(src / name, receipt / name)
        shutil.copy2(src / "dockerscripts/docker-entrypoint.sh", context / "docker-entrypoint.sh")
        dockerfile = context / "Dockerfile"
        dockerfile.write_text(
            f"FROM {BASE}\n"
            f'LABEL org.opencontainers.image.source="{UPSTREAM.removesuffix(".git")}" '
            f'org.opencontainers.image.revision="{COMMIT}" '
            f'org.opencontainers.image.version="{TAG}"\n'
            "RUN apk add --no-cache curl ca-certificates shadow util-linux\n"
            "COPY minio /usr/local/bin/minio\n"
            "COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh\n"
            "COPY LICENSE CREDITS /licenses/\n"
            'VOLUME ["/data"]\nEXPOSE 9000\n'
            'ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]\nCMD ["minio"]\n'
        )
        # The image ID and binary hash belong to this build; record both before adding a tag.
        image_id = command(docker, "build", "--platform", platform, "-q", str(context))
        version = command(
            docker, "run", "--rm", "--network", "none", image_id, "minio", "--version"
        )
        if TAG not in version or COMMIT not in version:
            raise ValueError("built binary did not report the pinned release and commit")
        image = f"agent-memory-minio:{TAG.lower()}-{arch}-{image_id.removeprefix('sha256:')[:12]}"
        command(docker, "tag", image_id, image)
        archive = receipt / "minio-source.tar.gz"
        command(git, "archive", "--format=tar.gz", f"--output={archive}", COMMIT, cwd=src)
        shutil.copy2(dockerfile, receipt / "Dockerfile")
        shutil.copy2(__file__, receipt / Path(__file__).name)
        (receipt / "image.txt").write_text(image + "\n")
        (receipt / "source.json").write_text(
            json.dumps(
                {
                    "upstream": UPSTREAM,
                    "tag": TAG,
                    "tag_object": TAG_OBJECT,
                    "commit": COMMIT,
                    "source_archive_sha256": sha256(archive),
                    "binary_sha256": sha256(binary),
                    "go": GO_VERSION,
                    "base": BASE,
                    "platform": platform,
                    "image": image,
                    "image_id": image_id,
                    "version_output": version,
                    "license": "AGPL-3.0-or-later",
                },
                indent=2,
            )
            + "\n"
        )
        files = sorted(receipt.iterdir())
        (receipt / "SHA256SUMS").write_text("".join(f"{sha256(p)}  {p.name}\n" for p in files))
        receipt.rename(output)
    logging.info("MINIO_IMAGE=%s\nSource, license and checksums: %s", image, output)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repository", default=UPSTREAM, help="upstream or its local Git mirror")
    args = parser.parse_args()
    build(args.output.resolve(), args.repository)
