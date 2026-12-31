"""Version detection and self-contained installation for the frozen WorkSwarm host."""

import json
import logging
import os
import sys
from types import SimpleNamespace

import pytest
import yaml

from jiuwen_memory_adapter.jiuwenswarm import security_install
from jiuwen_memory_adapter.jiuwenswarm.document_range import parse_line_range

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(("args", "expected"), [
    ({}, None),
    ({"offset": 2}, (2, 10**9)),
    ({"limit": 3}, (1, 3)),
    ({"offset": -2, "limit": 0}, (1, 0)),
    ({"offset": "4", "limit": "2"}, (4, 5)),
])
def test_document_range_preserves_read_bounds(args, expected):
    assert parse_line_range(args) == expected


def _desktop(tmp_path, version="0.2.12", *, backend_version=None):
    resources = tmp_path / "WorkSwarm" / "resources"
    app = resources / "app"
    app.mkdir(parents=True)
    (app / "package.json").write_text(
        json.dumps({"name": "jiuwenswarm-electron", "version": version}), encoding="utf-8",
    )
    backend = resources / "backend"
    ver = backend_version or version
    meta = backend / "_internal" / f"workswarm-{ver}.dist-info"
    meta.mkdir(parents=True)
    (backend / "workswarm.exe").touch()
    (meta / "METADATA").write_text(f"Name: workswarm\nVersion: {ver}\n", encoding="utf-8")
    return resources.parent


def _setup(tmp_path, version="0.2.12"):
    data = tmp_path / "instance"
    config = data / "config"
    config.mkdir(parents=True)
    (config / "config.yaml").write_text(f"config_version: {version} · test\n", encoding="utf-8")
    sdk = tmp_path / "memory.yaml"
    sdk.write_text("globals: {privacy_enabled: true}\n", encoding="utf-8")
    return dict(
        data_dir=data, memory_config=sdk, owner="fixture", origin="http://localhost", mcp=[],
    )


def test_desktop_bundle_uses_profile_and_carries_runtime(tmp_path, monkeypatch):
    host = _desktop(tmp_path)
    args = _setup(tmp_path)
    data = args["data_dir"]
    (data / "profile").mkdir()
    monkeypatch.setattr(security_install, "_gateway_paths", lambda: pytest.fail("host import"))
    target = security_install.install(**args, workswarm_dir=host)
    assert target == data / "profile" / "application_plugins" / "memoryvault"
    manifest = yaml.safe_load((target / "extension.yaml").read_text(encoding="utf-8"))
    assert manifest["min_jiuwenswarm_version"] == "0.2.12"
    for name in (
        "extension.py", "extension.yaml", "frontend/settings.js", "jiuwenswarm/extension.py",
        "jiuwenswarm/document_range.py",
        "jiuwenswarm/security_worker.py", "agent_security/__init__.py",
        "agent_security/backend_catalog.json", "agent_security/policy_schema.json",
        "agent_security/detectors/regex.py", "agent_security/adapters/_runtime_openjiuwen.py",
    ):
        assert (target / name).is_file(), name
    assert not (target / "jiuwen_memory").exists()
    assert not (target / "agent_security" / "examples").exists()
    assert security_install.read_installation(data / "infra")["owner"] == "fixture"
    with pytest.raises(ValueError, match="existing"):
        security_install.install(**{**args, "owner": "other"}, workswarm_dir=host)
    assert security_install.read_installation(data / "infra")["owner"] == "fixture"


def test_missing_profile_does_not_install_into_root(tmp_path):
    args = _setup(tmp_path)
    data = args["data_dir"]
    before = set(data.rglob("*"))
    with pytest.raises(ValueError, match="profile"):
        security_install.install(**args, workswarm_dir=_desktop(tmp_path))
    assert set(data.rglob("*")) == before


@pytest.mark.parametrize("invalid", ["manifest", "name", "executable"])
def test_reject_invalid_desktop_before_writing(tmp_path, invalid):
    host = _desktop(tmp_path)
    args = _setup(tmp_path)
    data = args["data_dir"]
    (data / "profile").mkdir()
    if invalid == "executable":
        (host / "resources" / "backend" / "workswarm.exe").unlink()
    else:
        manifest = host / "resources" / "app" / "package.json"
        value = [] if invalid == "manifest" else {"name": "other", "version": "0.2.12"}
        manifest.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ValueError, match="WorkSwarm"):
        security_install.install(**args, workswarm_dir=host)
    assert not (data / "profile" / "application_plugins").exists()
    assert not (data / "infra").exists()


def test_install_cli_logs_published_directory(tmp_path, monkeypatch, caplog):
    args = _setup(tmp_path)
    data = args["data_dir"]
    (data / "profile").mkdir()
    monkeypatch.setattr(sys, "argv", [
        "security_install", "--workswarm-dir", str(_desktop(tmp_path)),
        "--data-dir", str(data), "--memory-config", str(args["memory_config"]),
        "--owner", args["owner"], "--origin", args["origin"],
    ])
    monkeypatch.setenv("JIUWENSWARM_DATA_DIR", str(tmp_path / "previous"))
    monkeypatch.setenv("AGENT_GATEWAY_DATA_DIR", str(tmp_path / "previous"))
    with caplog.at_level(logging.INFO, logger=security_install.__name__):
        security_install.main()
    assert os.environ["AGENT_GATEWAY_DATA_DIR"] == str(data.resolve())
    assert os.environ["JIUWENSWARM_DATA_DIR"] == str(data.resolve())
    target = data / "profile" / "application_plugins" / "memoryvault"
    assert target.is_dir()
    assert f"Installed memoryVault: {target}" in caplog.messages


@pytest.mark.parametrize(("desktop", "backend", "config"), [
    ("0.2.10", "0.2.10", "0.2.10"),
    ("0.2.12", "0.2.10", "0.2.12"),
    ("0.2.11", "0.2.11", "0.2.11"),
    ("0.2.12", "0.2.12", "0.2.10"),
])
def test_invalid_version_leaves_instance_untouched(tmp_path, desktop, backend, config):
    host = _desktop(tmp_path, desktop, backend_version=backend)
    args = _setup(tmp_path, version=config)
    data = args["data_dir"]
    (data / "profile").mkdir()
    before = set(data.rglob("*"))
    with pytest.raises(ValueError, match="version"):
        security_install.install(**args, workswarm_dir=host)
    assert set(data.rglob("*")) == before


def test_missing_core_does_not_publish_a_partial_extension(tmp_path, monkeypatch):
    args = _setup(tmp_path)
    data = args["data_dir"]
    (data / "profile").mkdir()
    original = security_install.files

    def resources(name):
        if name.endswith("agent_security"):
            raise ModuleNotFoundError(name)
        return original(name)

    monkeypatch.setattr(security_install, "files", resources)
    with pytest.raises(ValueError, match="matching memoryVault"):
        security_install.install(**args, workswarm_dir=_desktop(tmp_path))
    assert not (data / "profile" / "application_plugins" / "memoryvault").exists()
    assert not (data / "infra").exists()


@pytest.mark.parametrize("existing", [False, True], ids=["fresh", "upgrade"])
@pytest.mark.parametrize("failure", ["write", "replace"])
def test_desktop_manifest_failure_allows_direct_retry(tmp_path, monkeypatch, existing, failure):
    args = _setup(tmp_path)
    data = args["data_dir"]
    (data / "profile").mkdir()
    host = _desktop(tmp_path)
    target = data / "profile" / "application_plugins" / "memoryvault"
    settings = data / "infra" / "memoryvault" / "installation.json"
    settings.parent.mkdir(parents=True)
    previous = json.dumps({
        "owner": "previous", "origin": args["origin"],
        "memory_config": str(args["memory_config"]), "mcp": ["previous_tool"],
    }, indent=2).encode("utf-8")
    if existing:
        settings.write_bytes(previous)
    replace = os.replace

    def fail_write(_data, stream):
        stream.write("{")
        raise OSError("manifest write failed")

    def fail_manifest(src, dst):
        if dst == settings:
            raise PermissionError("manifest locked")
        return replace(src, dst)

    with monkeypatch.context() as fault:
        if failure == "write":
            fault.setattr(json, "dump", fail_write)
        else:
            fault.setattr(os, "replace", fail_manifest)
        with pytest.raises(OSError, match="manifest"):
            security_install.install(**args, workswarm_dir=host)
    assert not target.exists()
    assert set(settings.parent.iterdir()) == ({settings} if existing else set())
    if existing:
        assert settings.read_bytes() == previous
    assert security_install.install(**args, workswarm_dir=host) == target
    assert (target / "extension.yaml").is_file()
    assert security_install.read_installation(data / "infra")["owner"] == args["owner"]


def test_python_gateway_requires_profile_api(tmp_path, monkeypatch):
    args = _setup(tmp_path)
    data = args["data_dir"]
    paths = SimpleNamespace(get_user_workspace_dir=lambda: data)
    monkeypatch.setattr(security_install, "_gateway_paths", lambda: paths)
    with pytest.raises(ValueError, match="0.2.12 Gateway"):
        security_install.install(**args)
    assert not (data / "infra").exists()


@pytest.mark.parametrize("version", ["0.2.12", "0.2.10"])
def test_python_gateway_checks_version_before_installing(tmp_path, monkeypatch, version):
    args = _setup(tmp_path, version=version)
    data = args["data_dir"]
    paths = SimpleNamespace(
        get_user_workspace_dir=lambda: data,
        get_application_plugins_dir=lambda: data / "profile" / "application_plugins",
        get_config_dir=lambda: data / "config",
    )
    monkeypatch.setattr(security_install, "_gateway_paths", lambda: paths)
    if version == "0.2.10":
        before = set(data.rglob("*"))
        with pytest.raises(ValueError, match="version"):
            security_install.install(**args)
        assert set(data.rglob("*")) == before
        return
    target = security_install.install(**args)
    assert target == paths.get_application_plugins_dir() / "memoryvault"
    assert (target / "extension.py").is_file()
    assert not (target / "agent_security").exists()
