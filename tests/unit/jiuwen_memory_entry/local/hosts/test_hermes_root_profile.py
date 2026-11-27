"""Hermes root instance: ``profile=default`` must write the root ``config.yaml``."""

from __future__ import annotations

import pytest

from jiuwen_memory_entry.local.hosts import HostInstall
from jiuwen_memory_entry.local.hosts.hermes import HermesMcpWriter
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.scan import PathView

pytestmark = pytest.mark.unit


def _install(profile: str) -> HostInstall:
    return HostInstall("hermes-1", "hermes", "hermes-1", "p", profile=profile)


def _probe(home):
    view = PathView([home], depth=2, max_entries=1000)
    return HOSTS["hermes"].probe(view)


def test_default_profile_writes_root_config(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text("mcp_servers: {}\n", encoding="utf-8")
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(home))

    HermesMcpWriter().merge(_install("default"))

    assert (home / "config.yaml").is_file(), "the root instance uses the root config"
    assert not (home / "profiles" / "default" / "config.yaml").exists(), (
        "default is the root instance, not a named profile directory"
    )


def test_probe_then_connect_writes_root_config(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text("mcp_servers: {}\n", encoding="utf-8")
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(home))

    root = next(result for result in _probe(home) if result.instance["profile"] == "default")
    HermesMcpWriter().merge(_install(root.instance["profile"]))

    assert (home / "config.yaml").is_file(), "the probed root instance writes the root config"
    assert not (home / "profiles" / "default" / "config.yaml").exists()


def test_named_profile_still_writes_profile_config(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("JIUWEN_HERMES_HOME", str(home))

    HermesMcpWriter().merge(_install("dev"))

    assert (home / "profiles" / "dev" / "config.yaml").is_file(), (
        "a named profile keeps its own config directory"
    )
    assert not (home / "config.yaml").exists(), "a named profile must not touch the root config"
