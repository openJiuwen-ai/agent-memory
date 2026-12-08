"""Keep local Agent unit tests independent of software installed on the test machine."""

import pytest

from jiuwen_memory_entry.local.hosts import windows_desktop


@pytest.fixture(autouse=True)
def no_registered_desktop_installs(monkeypatch):
    monkeypatch.setattr(windows_desktop, "winreg", None)


@pytest.fixture
def link_directory(request):
    def link(target, alias):
        try:
            alias.symlink_to(target, target_is_directory=True)
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
            # Windows directory junctions exercise the same resolution without elevation.
            import _winapi

            _winapi.CreateJunction(str(target), str(alias))
            request.addfinalizer(alias.rmdir)
        else:
            request.addfinalizer(alias.unlink)

    return link
