"""``step_reload`` waits for the requested reload generation (B5)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from jiuwen_memory.api import ValidationError
from jiuwen_memory_entry.local import install as install_module

pytestmark = pytest.mark.unit

DISCOVERY = SimpleNamespace(instance_nonce="nonce")


class _StaleStatusClient:
    """Reload targets generation 5; the first status still reports the old one."""

    statuses: list[dict] = []
    seen: list[int] = []

    def __init__(self, _discovery, _token) -> None:
        pass

    @staticmethod
    def reload() -> dict:
        return {"target_generation": 5}

    @classmethod
    def status(cls) -> dict:
        item = cls.statuses.pop(0)
        cls.seen.append(item["reload_generation"])
        return item


def test_step_reload_waits_for_generation(monkeypatch):
    _StaleStatusClient.statuses = [
        {"instance_nonce": "nonce", "reloading": False, "reload_generation": 4},
        {"instance_nonce": "nonce", "reloading": False, "reload_generation": 4},
        {"instance_nonce": "nonce", "reloading": False, "reload_generation": 5},
    ]
    _StaleStatusClient.seen = []
    monkeypatch.setattr(install_module, "ServiceClient", _StaleStatusClient)
    monkeypatch.setattr(install_module.time, "sleep", lambda _seconds: None)

    install_module.step_reload(None, None, "token", DISCOVERY)

    assert _StaleStatusClient.seen == [4, 4, 5], (
        "旧 generation 且 reloading=False 时不得提前返回，直到 generation 推进到目标"
    )


def test_step_reload_falls_back_to_reloading_flag(monkeypatch):
    """An older service without reload_generation still uses the reloading flag."""

    class _LegacyClient:
        statuses = [
            {"instance_nonce": "nonce", "reloading": True},
            {"instance_nonce": "nonce", "reloading": False},
        ]
        seen: list[bool] = []

        def __init__(self, _discovery, _token) -> None:
            pass

        @staticmethod
        def reload() -> dict:
            return {}

        @classmethod
        def status(cls) -> dict:
            item = cls.statuses.pop(0)
            cls.seen.append(item["reloading"])
            return item

    monkeypatch.setattr(install_module, "ServiceClient", _LegacyClient)
    monkeypatch.setattr(install_module.time, "sleep", lambda _seconds: None)

    install_module.step_reload(None, None, "token", DISCOVERY)

    assert _LegacyClient.seen == [True, False], "无 reload_generation 时沿用 reloading 判断"


def test_step_reload_accepts_pending_reload_during_an_import(monkeypatch):
    class _DeferredClient:
        seen = 0

        def __init__(self, _discovery, _token) -> None:
            pass

        @staticmethod
        def reload() -> dict:
            return {"target_generation": 5}

        @classmethod
        def status(cls) -> dict:
            cls.seen += 1
            return {
                "instance_nonce": "nonce",
                "reloading": False,
                "reload_deferred": True,
                "reload_generation": 4,
            }

    monkeypatch.setattr(install_module, "ServiceClient", _DeferredClient)
    assert install_module.step_reload(None, None, "token", DISCOVERY)
    assert _DeferredClient.seen == 1


def test_step_reload_rejects_a_changed_instance_before_returning_deferred(monkeypatch):
    class _ChangedInstanceClient:
        def __init__(self, _discovery, _token) -> None:
            pass

        @staticmethod
        def reload() -> dict:
            return {"target_generation": 5}

        @staticmethod
        def status() -> dict:
            return {
                "instance_nonce": "different",
                "reloading": False,
                "reload_deferred": True,
            }

    monkeypatch.setattr(install_module, "ServiceClient", _ChangedInstanceClient)

    with pytest.raises(ValidationError, match="service instance changed during connect"):
        install_module.step_reload(None, None, "token", DISCOVERY)
