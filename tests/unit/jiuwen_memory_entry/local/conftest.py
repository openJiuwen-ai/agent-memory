"""Keep local Agent unit tests independent of software installed on the test machine."""

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from jiuwen_memory_entry.local.hosts import macos_apps, windows_desktop


@pytest.fixture(autouse=True)
def no_registered_desktop_installs(monkeypatch):
    monkeypatch.setattr(windows_desktop, "winreg", None)
    monkeypatch.setattr(windows_desktop, "codex_package_roots", lambda: ())
    monkeypatch.setattr(macos_apps, "application_roots", lambda: ())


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


@pytest.fixture
def dsh(tmp_path, monkeypatch):
    """Exercise the real writer and CLI arguments against a per-profile DSH double."""
    from jiuwen_memory_entry.local.hosts import registry
    from jiuwen_memory_entry.local.hosts.dsh import PACKAGE

    launcher = tmp_path / "dsh.exe"
    launcher.touch()
    monkeypatch.setattr(
        registry,
        "agent_executable",
        lambda *names, **_kwargs: launcher if "dsh" in names else None,
    )
    root = tmp_path / "dsh"
    (root / "profiles" / "desktop").mkdir(parents=True)
    monkeypatch.setenv("JIUWEN_DSH_HOME", str(root))
    host = SimpleNamespace(
        root=root, marker=root / "jiuwen-memory.json", installed={"desktop": False},
        removed=[], allow_remove=True, allow_web_add=True,
    )

    def run(args, *, env, **_kwargs):
        if Path(env.get("DSH_HOME", "")) != root:
            raise AssertionError(f"unexpected DSH_HOME: {env.get('DSH_HOME')!r} != {root}")
        profile = args[args.index("--profile") + 1]
        if "list" in args:
            installed = host.installed.get(profile, False)
            output = PACKAGE if installed else ""
            return subprocess.CompletedProcess(args, int(installed is None), output)
        if "remove" in args:
            if not host.allow_remove:
                return subprocess.CompletedProcess(args, 1)
            host.removed.append(profile)
        elif profile == "web" and not host.allow_web_add:
            return subprocess.CompletedProcess(args, 1)
        host.installed[profile] = "add" in args
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", run)
    return host
