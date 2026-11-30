"""``step_reload`` waits for the requested reload generation (B5)."""

from __future__ import annotations

import pytest

from jiuwen_memory_entry.local import install as install_module

pytestmark = pytest.mark.unit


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
        {"reloading": False, "reload_generation": 4},
        {"reloading": False, "reload_generation": 4},
        {"reloading": False, "reload_generation": 5},
    ]
    _StaleStatusClient.seen = []
    monkeypatch.setattr(install_module, "ServiceClient", _StaleStatusClient)
    monkeypatch.setattr(install_module.time, "sleep", lambda _seconds: None)

    install_module.step_reload(None, None, "token", object())

    assert _StaleStatusClient.seen == [4, 4, 5], (
        "旧 generation 且 reloading=False 时不得提前返回，直到 generation 推进到目标"
    )


def test_step_reload_falls_back_to_reloading_flag(monkeypatch):
    """An older service without reload_generation still uses the reloading flag."""

    class _LegacyClient:
        statuses = [
            {"reloading": True},
            {"reloading": False},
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

    install_module.step_reload(None, None, "token", object())

    assert _LegacyClient.seen == [True, False], "无 reload_generation 时沿用 reloading 判断"
