# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The offline instructions must tell operators how to satisfy the shipped Compose profile."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from deploy.delivery.pack_images import installation_guide

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("profile", ["online", "local", "postgres"])
def test_installation_guide_lists_required_compose_variables(profile):
    source = ROOT / "deploy/docker" / profile / "docker-compose.yml"
    required = set(re.findall(r"\$\{(\w+):\?", source.read_text()))
    guide = installation_guide(profile)
    assert "GOVERNANCE_VOLUME_REFERENCE" in required
    assert all(name in guide for name in required)


@pytest.mark.parametrize("failure", ["recreate", "list", "revoke"])
def test_smoke_retains_issued_fingerprint_for_cleanup(monkeypatch, tmp_path, failure):
    from deploy.delivery import smoke

    fingerprint = "a" * 64
    revoked = []

    def compose(*args):
        if args[0] == "ps":
            return json.dumps([
                {"Service": service, "Health": "healthy"}
                for service in ("postgres", "agent-memory", "elasticsearch")
            ])
        if args[0] == "port":
            return "127.0.0.1:8137"
        if failure == "recreate":
            raise RuntimeError("recreate failed")
        return ""

    def maintenance(root, operation, *args):
        if operation == "issue":
            return {"key": "test-only-secret", "key_fp": fingerprint}
        if operation == "list":
            if failure == "list":
                raise RuntimeError("list failed")
            return {"keys": [{"key_fp": fingerprint}]}
        assert operation == "revoke"
        revoked.append(args)
        if failure == "revoke":
            raise RuntimeError("container offline")
        return {"revoked": True}

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AGENT_MEMORY_ROOT_API_KEY", "test-only-root")
    monkeypatch.setattr("sys.argv", ["smoke.py"])
    monkeypatch.setattr(smoke, "compose", compose)
    monkeypatch.setattr(smoke, "maintenance", maintenance)
    monkeypatch.setattr(smoke, "request", lambda *args: {})
    message = fingerprint if failure == "revoke" else f"{failure} failed"
    with pytest.raises(RuntimeError, match=message) as error:
        smoke.main()
    assert "test-only" not in str(error.value)
    assert revoked == [(fingerprint,)]


@pytest.mark.parametrize("profile", ["local", "postgres", "online"])
def test_nonsecret_mounts_readable_with_restrictive_umask(tmp_path, monkeypatch, profile):
    from deploy.delivery import pack_images

    source = tmp_path / "deploy/docker" / profile
    source.mkdir(parents=True)
    for name in ("config.yml", "docker-compose.yml", ".env.example"):
        shutil.copyfile(ROOT / "deploy/docker" / profile / name, source / name)
    (source / "config.yml").chmod(0o600)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/pg_schema.sql").write_text("SELECT 1;")
    (tmp_path / "deploy/delivery").mkdir()
    for name in ("smoke.py", "OPERATIONS.md"):
        (tmp_path / "deploy/delivery" / name).touch()
    for model in ("bge-m3", "bge-reranker-v2-m3"):
        folder = source.parent / "models" / model
        folder.mkdir(parents=True, mode=0o700)
        (folder / "config.json").touch(mode=0o600)
        (folder / ".env").touch(mode=0o600)

    def docker(command, **kwargs):
        if command[1] == "image":
            return json.dumps([{"Id": "sha256:abc", "Os": "linux", "Architecture": "arm64"}])
        if command[1] == "run":
            mount = Path(command[command.index("-v") + 1].split(":")[0])
            assert mount.stat().st_mode & 0o777 == 0o644
            return "{}"
        return "sha256:abc"

    monkeypatch.setattr(pack_images, "ROOT", tmp_path)
    monkeypatch.setattr(shutil, "which", lambda name: "/bin/docker")
    monkeypatch.setattr(subprocess, "check_output", docker)
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0))
    output = tmp_path / "bundle"
    previous = os.umask(0o077)
    try:
        pack_images.package(profile, output)
    finally:
        os.umask(previous)
    assert (source / "config.yml").stat().st_mode & 0o777 == 0o600
    assert not list(output.rglob(".env"))
    if profile == "postgres":
        assert (output / "pg_schema.sql").stat().st_mode & 0o777 == 0o644
    if profile == "local":
        assert (output / "models").stat().st_mode & 0o777 == 0o755
        for model in ("bge-m3", "bge-reranker-v2-m3"):
            folder = output / "models" / model
            assert folder.stat().st_mode & 0o777 == 0o755
            assert (folder / "config.json").stat().st_mode & 0o777 == 0o644
