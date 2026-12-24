"""Shared Portal test fixtures."""

import pytest


@pytest.fixture
def mock_media_executables(monkeypatch):
    """Media processes are simulated in video resource tests, including binary discovery."""
    for module in ("jiuwen_memory.control.video_archive_impl.library",
                   "jiuwen_memory.common.media.media_impl.previews"):
        monkeypatch.setattr(
            f"{module}.resolve_executable",
            lambda name: f"/mock-tools/{name}",
        )
