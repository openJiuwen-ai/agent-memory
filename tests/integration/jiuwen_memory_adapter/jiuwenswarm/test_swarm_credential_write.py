"""Verify credential compatibility is scoped to the native Swarm SDK options."""

from copy import deepcopy

import pytest

pytest.importorskip("jiuwenswarm")

from jiuwenswarm.agents.harness.common.memory import jiuwen_rail_builder as builder

from jiuwen_memory_adapter.jiuwenswarm.security_write import install_swarm_sdk_write_compatibility

pytestmark = pytest.mark.integration


def test_native_swarm_writer_uses_credential_only_overlay(monkeypatch):
    initial = {
        "globals": {"privacy_enabled": True},
        "privacy": {"default": {"target": "regex", "params": {
            "use_builtin_rules": True,
            "rules": [
                {"category": "credential.custom", "pattern": "test_only"},
                {"category": "pii.custom", "pattern": "test_only"},
            ],
            "rule_overrides": {"email": {"enabled": False}},
        }}},
    }

    def options(config):
        return ({"config_dict": config["sdk"]}, "document-root") if "sdk" in config else (
            {"base_url": "http://example.test"}, None
        )

    monkeypatch.setattr(builder, "memory_connection_options", options)
    sdk = {"memory": {"builtin": {"provider": "jiuwen"}}, "sdk": deepcopy(initial)}
    uninstall = install_swarm_sdk_write_compatibility()
    try:
        changed, root = builder.memory_connection_options(sdk)
        assert root == "document-root"
        updated = changed["config_dict"]
        assert updated["globals"] == initial["globals"]
        params = updated["privacy"]["default"]["params"]
        assert params["rule_overrides"]["credential_value"] == {"enabled": False}
        assert params["rule_overrides"]["email"] == {"enabled": False}
        assert params["rules"][0]["enabled"] is False
        assert params["rules"][1] == initial["privacy"]["default"]["params"]["rules"][1]
        assert sdk["sdk"] == initial
        assert builder.memory_connection_options({"sdk": initial}) == options({"sdk": initial})
        assert builder.memory_connection_options({"memory": sdk["memory"]}) == options({})
        off = deepcopy(sdk)
        off["sdk"]["globals"]["privacy_enabled"] = False
        assert builder.memory_connection_options(off) == options(off)
    finally:
        uninstall()
    assert builder.memory_connection_options(sdk) == options(sdk)
