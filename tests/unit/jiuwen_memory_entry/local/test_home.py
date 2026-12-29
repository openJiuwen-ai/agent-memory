"""Data home, init template and model references (F17 D1 / Task 5)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import yaml

from jiuwen_memory.api import sdk_continuity_runtime_identity
from jiuwen_memory.common.errors import ConflictError
from jiuwen_memory_entry.local.home import (
    MemoryHome,
    ModelSettings,
    init_home,
    resolve_home,
)

pytestmark = pytest.mark.unit

MODEL = ModelSettings(
    llm_base_url="https://api.deepseek.com",
    llm_model="deepseek-v4-pro",
    llm_api_key_ref="env:JIUWEN_MEMORY_LLM_KEY",
    embedder_base_url="https://api.siliconflow.cn/v1",
    embedder_model="BAAI/bge-m3",
    embedder_api_key_ref="JIUWEN_MEMORY_EMBED_KEY",
)


def _initialized(tmp_path) -> tuple[MemoryHome, dict]:
    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=MODEL)
    settings = yaml.safe_load(home.service_config.read_text(encoding="utf-8"))
    return home, settings


def test_template_has_no_memory_backends(tmp_path):
    _, settings = _initialized(tmp_path)
    memory = settings["memory_api"]
    assert "llm_max_tokens" not in memory["globals"], "模板不应将普通调用默认值写成显式上限"
    for namespace in ("kv_store", "audit", "permission"):
        for name, spec in memory[namespace].items():
            assert spec["target"] != "memory", f"{namespace}.{name} uses an in-memory backend"
            db_path = (spec.get("params") or {}).get("db_path")
            assert db_path != ":memory:", f"{namespace}.{name} uses a transient database"
    assert memory["kv_store"]["registry"]["params"]["fixed_path"] is True
    assert memory["continuity"]["default"]["params"]["registry_store"] == "registry"


@pytest.mark.parametrize("dedicated", [True, False])
def test_only_swarm_home_separates_the_chat_default(tmp_path, dedicated):
    from jiuwen_memory_entry.local.swarm_model import load_service_settings

    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=home.root / "documents", model=MODEL, swarm_managed=dedicated)
    settings = yaml.safe_load(home.service_config.read_text(encoding="utf-8"))
    settings["memory_api"]["globals"]["llm_max_tokens"] = 4096
    original = yaml.safe_dump(settings)
    home.service_config.write_text(original, encoding="utf-8")
    defaults = load_service_settings(home)["memory_api"]["globals"]
    assert defaults["llm_max_tokens"] == 4096
    assert defaults.get("llm_max_tokens_as_default", False) is dedicated
    assert home.service_config.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("frozen", [True, False])
def test_service_preserves_relative_storage_on_reload(tmp_path, monkeypatch, frozen):
    from jiuwen_memory_entry.local.install import InstanceRef, step_install_id, step_token
    from jiuwen_memory_entry.local.swarm_model import load_service_settings

    home, settings = _initialized(tmp_path)
    host = tmp_path / "host"
    host.mkdir()
    memory = settings["memory_api"]
    memory["authenticator"]["default"]["params"]["db_path"] = "private/tokens.db"
    memory["markdown_store"]["default"]["params"]["root"] = "../docs"
    original = yaml.safe_dump(settings)
    home.service_config.write_text(original, encoding="utf-8")
    monkeypatch.chdir(host)
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    child = MemoryHome(Path("..") / home.root.name).enter_background_directory()
    assert Path.cwd() == home.root, "child retained the launcher directory"
    assert child.canonical == home.canonical, "discovery must keep the same home"
    (host / "private").mkdir()
    install = step_install_id(
        child, "jiuwenswarm", capture=None, project="default", org="local",
        instance=InstanceRef("jiuwenswarm", str(host)),
    )
    step_token(child, install)
    assert (host / "private/tokens.db").is_file(), "wrong install DB"
    for _ in range(2):
        runtime = load_service_settings(child)["memory_api"]
        assert runtime["kv_store"] == memory["kv_store"], "absolute DB paths changed"
        token_db = runtime["authenticator"]["default"]["params"]["db_path"]
        assert token_db == str(host / "private/tokens.db"), "service and installer disagree"
        root = runtime["markdown_store"]["default"]["params"]["root"]
        assert Path(root).resolve() == tmp_path / "docs", "document root changed on reload"
    assert home.service_config.read_text(encoding="utf-8") == original, "config was rewritten"
    monkeypatch.setenv("PYTHONPATH", "relative")
    env = child.worker_env()
    assert os.environ["PYTHONPATH"] == "relative", "parent environment was changed"
    if frozen:
        assert env["PYTHONPATH"] == "relative", "frozen interpreter manages its own modules"
    else:
        paths = env["PYTHONPATH"].split(os.pathsep)
        assert str(host / "relative") in paths, "relative import path changed"
        assert env["PYTHONSAFEPATH"] == "1", "worker should not import from the data directory"
    monkeypatch.setattr(os, "environ", env)
    worker = MemoryHome(home.root).enter_background_directory(worker=True)
    step_token(worker, install)
    assert not (home.root / "private/tokens.db").exists(), "worker created a second DB"


def test_in_process_service_does_not_change_directory(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local import service

    previous = Path.cwd()
    monkeypatch.setattr(service.LocalService, "serve", lambda self: 0)
    assert service.main([str(tmp_path)]) == 0, "in-process service failed"
    assert Path.cwd() == previous, "in-process service changed the caller's directory"


def test_template_passes_continuity_identity(tmp_path):
    _, settings = _initialized(tmp_path)
    path, digest = sdk_continuity_runtime_identity(settings["memory_api"])
    assert path and digest, "continuity identity was not derived"


def test_template_carries_local_policies_and_document_mode(tmp_path):
    _, settings = _initialized(tmp_path)
    memory = settings["memory_api"]
    params = memory["continuity"]["default"]["params"]
    assert params["mode"] == "continuity"
    assert params["single_writer"] is True
    assert params["self_bind"] is True
    assert params["admin_manage_tasks"] is True
    assert memory["globals"]["write_document"] is True
    assert memory["globals"]["watch_document"] is True
    assert memory["authenticator"]["default"]["target"] == "local_token"
    assert memory["binding_policy"]["default"]["target"] == "loopback"
    assert settings["local"]["org"] == "local"
    assert "capture" not in settings["local"], "capture is managed per install, not service config"
    assert memory["globals"]["llm_api_key"] == "${JIUWEN_MEMORY_LLM_KEY}"
    assert memory["globals"]["embedder_api_key"] == "${JIUWEN_MEMORY_EMBED_KEY}"


def test_resolve_home_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWEN_MEMORY_HOME", str(tmp_path / "custom"))
    assert resolve_home().root == tmp_path / "custom"
    monkeypatch.delenv("JIUWEN_MEMORY_HOME")
    home = resolve_home()
    if os.name == "nt":
        assert home.root.name == "jiuwen-memory"
    else:
        assert home.root == Path(os.path.expanduser("~/.jiuwen-memory"))


def test_private_write_retries_sharing_violations_and_cleans_up(tmp_path, monkeypatch):
    from jiuwen_memory_entry.local.home import _write_private

    path = tmp_path / "state.json"
    original = os.replace
    attempts = []

    def replace(source, target):
        attempts.append(source)
        if len(attempts) == 1:
            error = PermissionError("sharing violation")
            error.winerror = 32
            raise error
        original(source, target)

    monkeypatch.setattr(os, "replace", replace)
    _write_private(path, "first")
    _write_private(path, "second")
    assert attempts[0] == attempts[1] != attempts[2]
    assert path.read_text(encoding="utf-8") == "second"
    assert not list(tmp_path.glob("*.tmp"))

    with pytest.raises(UnicodeEncodeError):
        _write_private(path, "\ud800")
    assert path.read_text(encoding="utf-8") == "second"
    assert not list(tmp_path.glob("*.tmp"))

    def denied(*_):
        raise PermissionError("permission denied")

    monkeypatch.setattr(os, "replace", denied)
    with pytest.raises(PermissionError, match="permission denied"):
        _write_private(path, "third")
    assert path.read_text(encoding="utf-8") == "second"
    assert not list(tmp_path.glob("*.tmp"))


def test_init_refuses_existing(tmp_path):
    home, _ = _initialized(tmp_path)
    with pytest.raises(ConflictError):
        init_home(home, document_root=tmp_path / "docs", model=MODEL)
    init_home(home, document_root=tmp_path / "docs", model=MODEL, force=True)


def test_init_does_not_read_parent_env(monkeypatch, tmp_path):
    monkeypatch.setenv("JIUWEN_MEMORY_API_KEY", "leak")
    home = MemoryHome(tmp_path / "home")
    init_home(home, document_root=tmp_path / "docs", model=MODEL)
    assert "leak" not in home.service_config.read_text(encoding="utf-8")
    assert "${JIUWEN_MEMORY_LLM_KEY}" in home.service_config.read_text(encoding="utf-8")


def test_init_writes_layout_and_interpreter(tmp_path):
    home, _ = _initialized(tmp_path)
    assert home.service_config.is_file()
    assert home.interpreter_file.is_file()
    assert home.interpreter_file.read_text(encoding="utf-8").strip()
    if os.name != "nt":
        mode = home.service_config.stat().st_mode & 0o777
        assert mode == 0o600, f"service config is not private: {oct(mode)}"


def test_init_keeps_the_data_directory_private(tmp_path):
    home, _ = _initialized(tmp_path)
    if os.name == "nt":
        return
    for directory in (home.root, home.data_dir):
        mode = directory.stat().st_mode & 0o777
        assert mode == 0o700, f"{directory} is not owner-only: {oct(mode)}"


@pytest.mark.skipif(os.name != "nt", reason="Windows data directory initialization")
def test_windows_init_rejects_existing_file_as_data_directory(tmp_path):
    home = MemoryHome(tmp_path / "home")
    home.root.mkdir(parents=True)
    home.data_dir.write_text("not a directory", encoding="ascii")

    with pytest.raises(FileExistsError):
        init_home(home, document_root=tmp_path / "docs", model=MODEL)

    assert not home.service_config.exists()


def test_template_marks_remote_components_in_the_egress_report(tmp_path):
    from jiuwen_memory.api import EgressInventory
    from jiuwen_memory.common.embedder.embedder_impl import openai_embedder  # noqa: F401
    from jiuwen_memory.common.llm.llm_impl import openai_llm  # noqa: F401

    _, settings = _initialized(tmp_path)
    rows = EgressInventory.from_settings(settings["memory_api"]).as_list()
    embedder_row = next(row for row in rows if row["component"] == "embedder.default")
    assert embedder_row["destination"] != "local", "remote embedder reported as local"
    assert embedder_row["sends"] == ["document", "query"]
