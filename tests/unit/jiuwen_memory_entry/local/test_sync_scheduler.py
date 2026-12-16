"""Scheduled sync uses the same long write timeout as interactive sync."""

from types import SimpleNamespace

import pytest

from jiuwen_memory_entry.local import service as service_module
from jiuwen_memory_entry.local.home import MemoryHome

pytestmark = pytest.mark.unit


def test_scheduled_sync_extends_only_the_write_timeout(tmp_path, monkeypatch):
    home = MemoryHome(tmp_path)
    install = home.installs_dir / "codex-1"
    install.mkdir(parents=True)
    (install / "install.json").write_text(
        '{"sync": {"allowed": true, "interval": 60}}', encoding="utf-8",
    )
    (install / "token").write_text("test-token", encoding="utf-8")
    calls = []
    targets = []
    waits = iter([False, True])

    class Client:
        def __init__(self, discovery, token):
            pass

        @staticmethod
        def post(_path, payload, *, timeout=None):
            calls.append((payload, timeout))
            return 200, {"plan_id": "plan-1"}

    def thread(*, target, **_kwargs):
        targets.append(target)
        return SimpleNamespace(start=lambda: None)

    monkeypatch.setattr(service_module, "ServiceClient", Client)
    monkeypatch.setattr(service_module.discovery, "live_discovery", lambda _home: object())
    monkeypatch.setattr(service_module.threading, "Thread", thread)
    monkeypatch.setattr(
        service_module.threading, "Event",
        lambda: SimpleNamespace(wait=lambda _seconds: next(waits)),
    )
    instance = SimpleNamespace(home=home, _sync_last={})
    service_module.LocalService._start_sync_scheduler(instance)  # pylint: disable=protected-access
    targets[0]()
    assert calls == [({"dry_run": True}, None), ({"plan_id": "plan-1"}, 120.0)]
