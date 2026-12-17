"""Per-runtime recovery thread lifecycle."""

from __future__ import annotations

# pylint: disable=protected-access  # 测试直取内部装配与状态以断言接线行为
import os
import threading
from types import SimpleNamespace

import pytest

from jiuwen_memory_entry.local.home import MemoryHome
from jiuwen_memory_entry.local.service import LocalService
from jiuwen_memory_entry.portal.sessions import BrowserSessions

pytestmark = pytest.mark.unit


def test_stop_recovery_sets_the_runtime_event_and_joins(tmp_path):
    service = LocalService(MemoryHome(tmp_path / "home"))
    stop = threading.Event()
    worker = threading.Thread(target=stop.wait, daemon=True)
    worker.start()
    setattr(service, "_recovery_stop", stop)
    setattr(service, "_recovery_thread", worker)
    service.stop_recovery()
    assert stop.is_set()
    assert not worker.is_alive()
    assert vars(service)["_recovery_stop"] is None
    assert vars(service)["_recovery_thread"] is None


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX owner/group mode bits")
def test_startup_repairs_modes_of_an_upgraded_data_tree(tmp_path):
    """Older installs predate the 0700 layout; the service must fix them at startup."""
    from jiuwen_memory_entry.local.service import harden_private_paths

    home = MemoryHome(tmp_path / "home")
    for directory in (home.root, home.run_dir, home.installs_dir, home.data_dir):
        directory.mkdir(parents=True, exist_ok=True)
    secret = home.data_dir / "kv.db"
    secret.write_text("memory content", encoding="utf-8")
    os.chmod(home.data_dir, 0o755)
    os.chmod(secret, 0o644)

    harden_private_paths(home)

    assert home.data_dir.stat().st_mode & 0o777 == 0o700
    assert home.root.stat().st_mode & 0o777 == 0o700
    assert secret.stat().st_mode & 0o777 == 0o600


def test_valid_portal_session_prevents_idle_exit(tmp_path, monkeypatch):
    service = LocalService(MemoryHome(tmp_path / "home"))
    monkeypatch.setattr(service, "_clock", lambda: 700.0)
    monkeypatch.setattr(service, "_idle_since", 0.0)
    sessions = BrowserSessions()
    monkeypatch.setattr(service, "_server", SimpleNamespace(portal_sessions=sessions))
    try:
        grant = sessions.issue()
        assert service._should_exit_idle()
        assert sessions.redeem(grant)
        assert not service._should_exit_idle()
        sessions.revoke(lambda _: True)
        assert service._should_exit_idle()
    finally:
        sessions.close()


def test_pending_reload_prevents_idle_exit(tmp_path, monkeypatch):
    service = LocalService(MemoryHome(tmp_path / "home"))
    monkeypatch.setattr(service, "_clock", lambda: 700.0)
    monkeypatch.setattr(service, "_idle_since", 0.0)
    assert service._should_exit_idle()

    service._portal_import_activity.reload_pending = True

    assert not service._should_exit_idle()
