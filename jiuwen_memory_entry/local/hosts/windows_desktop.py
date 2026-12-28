# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Identify installed desktop clients before their user configuration exists."""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterator
from itertools import count
from pathlib import Path

if sys.platform == "win32":
    import winreg
else:
    winreg = None

_UNINSTALL = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
_SYSTEM_ENVIRONMENT = r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"
_WORKBUDDY_VERSION = re.compile(r"[0-9]+(?:\.[0-9]+)+(?:[-+][0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?")
_WORKBUDDY_RELEASE = re.compile(r"[0-9]+(?:\.[0-9]+)+")
_WORKBUDDY_VERSION_LIMIT = 32
_PRODUCTS = {
    "dsh": ("DeepSeek Harness", ("1bf39983-50d0-5fe0-9ef4-cece76f67c5e",)),
    "workbuddy": ("WorkBuddy", (
        "BFD312E9-1019-4F57-9F44-F86246833B50",
        "61A882F2-969F-45BF-A652-FA5C6B03DE22",
        "B7353D0F-D01C-4EC3-96A9-5CEA88358454",
        "E5979B74-105C-46B5-AED6-599C029B689D",
    )),
    "codebuddy": ("CodeBuddy", ()),
}


def _value(key, field: str) -> str:
    try:
        data, kind = winreg.QueryValueEx(key, field)
    except OSError:
        return ""
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(data, str):
        return ""
    return os.path.expandvars(data).strip()


def _key_names(uninstall, known: tuple[str, ...]) -> Iterator[tuple[str, bool]]:
    for name in known:
        yield name, True
    known_names = {name.casefold() for name in known}
    for index in count():
        try:
            name = winreg.EnumKey(uninstall, index)
        except OSError:
            return
        if name.casefold() not in known_names:
            yield name, False


def _registrations(host: str) -> Iterator[tuple[str, str, str]]:
    product, known = _PRODUCTS[host]
    # Installed Apps names may include a release or architecture after the product name.
    label = re.compile(rf"^{re.escape(product)}(?:$|[\s(（-])", re.IGNORECASE)
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive, _UNINSTALL, 0, winreg.KEY_READ | view) as uninstall:
                    for name, known_key in _key_names(uninstall, known):
                        try:
                            with winreg.OpenKey(uninstall, name, 0, winreg.KEY_READ | view) as key:
                                if not known_key and not label.match(_value(key, "DisplayName")):
                                    continue
                                yield (
                                    _value(key, "InstallLocation"),
                                    _value(key, "DisplayIcon"),
                                    _value(key, "DisplayVersion"),
                                )
                        except OSError:
                            continue
            except OSError:
                continue


def _local_path(path: Path) -> bool:
    # Extended-length local drive names also start with two backslashes.
    drive = path.drive.removeprefix("\\\\?\\").casefold()
    return path.is_absolute() and not drive.startswith(("\\", "unc\\"))


def codex_package_roots() -> Iterator[Path]:
    """Query the current user's registered Codex packages, including non-system drives."""
    if sys.platform != "win32":
        return
    import ctypes

    family = "OpenAI.Codex_2p2nqsd0c76g0"
    kernel = ctypes.windll.kernel32
    package_count = ctypes.c_uint32()
    size = ctypes.c_uint32()
    query = kernel.GetPackagesByPackageFamily
    # The first call returns ERROR_INSUFFICIENT_BUFFER for an installed package.
    if query(family, ctypes.byref(package_count), None, ctypes.byref(size), None) != 122:
        return
    names = (ctypes.c_wchar_p * package_count.value)()
    buffer = ctypes.create_unicode_buffer(size.value)
    if query(family, ctypes.byref(package_count), names, ctypes.byref(size), buffer) != 0:
        return
    for name in names[:package_count.value]:
        location = ctypes.create_unicode_buffer(32768)
        length = ctypes.c_uint32(len(location))
        if kernel.GetPackagePathByFullName(name, ctypes.byref(length), location) == 0:
            root = Path(location.value)
            if _local_path(root):
                yield root


def persistent_path_directories() -> tuple[Path, ...]:
    """Read saved user and machine Path values instead of a long-running process copy."""
    if winreg is None or not hasattr(winreg, "OpenKey"):
        return ()

    directories: dict[Path, None] = {}
    for parent, name in (
        (winreg.HKEY_CURRENT_USER, "Environment"),
        (winreg.HKEY_LOCAL_MACHINE, _SYSTEM_ENVIRONMENT),
    ):
        try:
            with winreg.OpenKey(parent, name, 0, winreg.KEY_READ) as key:
                value = _value(key, "Path")
        except OSError:
            continue
        for entry in value.split(os.pathsep):
            raw = entry.strip().strip('"')
            if not raw:
                continue
            try:
                candidate = Path(raw)
                if not _local_path(candidate):
                    continue
                path = candidate.resolve(strict=True)
                if _local_path(path) and path.is_dir():
                    directories[path] = None
            except (OSError, RuntimeError):
                continue
    return tuple(directories)


def _registered_paths(host: str) -> Iterator[tuple[Path, str]]:
    product, _ = _PRODUCTS[host]
    name = f"{product}.exe"
    for directory, icon, version in _registrations(host):
        paths = [Path(directory.strip('"')) / name] if directory else []
        icon = re.sub(r",\s*-?\d+$", "", icon.strip().strip('"')).strip().strip('"')
        if icon and Path(icon).name.casefold() == name.casefold():
            paths.append(Path(icon))
        for path in paths:
            try:
                if _local_path(path):
                    real = path.resolve()
                    if _local_path(real) and real.is_file():
                        yield real, version
            except (OSError, RuntimeError):
                continue


def _edition_package(directory: Path, expected: str) -> bool:
    manifest = (directory / "resources/app.asar.unpacked/cli/product.json").resolve()
    if not manifest.is_relative_to(directory):
        return False
    with manifest.open("rb") as stream:
        product = json.load(stream)
    folder = product.get("dataFolderName") if isinstance(product, dict) else None
    return isinstance(folder, str) and folder.casefold() == expected


def _workbuddy_app_exists(package: Path) -> bool:
    app = (package / "WorkBuddy-app.exe").resolve()
    return app.is_relative_to(package) and app.is_file()


def _workbuddy_upgrade(versions: Path, registered: str) -> Path | None:
    """Recover from an auto-update that removed the registered app without updating Windows."""
    if not _WORKBUDDY_RELEASE.fullmatch(registered):
        return None
    previous = tuple(map(int, registered.split(".")))
    candidates = {}
    seen_versions = 0
    with os.scandir(versions) as entries:
        for entry in entries:
            if not _WORKBUDDY_RELEASE.fullmatch(entry.name):
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue
            seen_versions += 1
            if seen_versions > _WORKBUDDY_VERSION_LIMIT:
                return None
            if tuple(map(int, entry.name.split("."))) <= previous:
                continue
            package = Path(entry.path)
            if package.resolve() == package and _workbuddy_app_exists(package):
                candidates[entry.name] = package

    if len(candidates) <= 1:
        return next(iter(candidates.values()), None)
    # Several releases may coexist during an update. Do not guess based on directory order.
    record = versions.parent / "activation.record"
    if record.resolve() != record or not record.is_file():
        return None
    with record.open("rb") as stream:
        lines = stream.read(1024).splitlines()
    if len(lines) >= 4 and lines[0] == b"WB-ACTIVATION-1" and lines[2] == b"healthy":
        return candidates.get(lines[3].decode("ascii"))
    return None


def _workbuddy_package(directory: Path, version: str) -> bool:
    try:
        return _edition_package(directory, ".workbuddy")
    except FileNotFoundError:
        pass

    # New installers register the launcher in the root and keep the app under versions/.
    if not _WORKBUDDY_VERSION.fullmatch(version):
        return False
    versions = directory / "versions"
    if versions.resolve() != versions:
        return False
    package = versions / version
    if package.resolve() != package:
        return False
    if not _workbuddy_app_exists(package):
        package = _workbuddy_upgrade(versions, version)
        if package is None:
            return False
    return _edition_package(package, ".workbuddy")


def first_launch_executable(host: str, directory: Path) -> Path | None:
    """Return a registered executable that can use this first-launch configuration."""
    if winreg is None:
        return None
    # A file or dangling symlink on the path prevents first-time configuration.
    parent = next(
        (p for p in (directory, *directory.parents) if p.exists() or p.is_symlink()), None
    )
    if parent is None or not parent.is_dir():
        return None
    for exe, version in _registered_paths(host):
        try:
            if host == "workbuddy" and not _workbuddy_package(exe.parent, version):
                continue
            if host == "codebuddy" and not _edition_package(exe.parent, ".codebuddy"):
                continue
            return exe
        except (OSError, ValueError, RuntimeError):
            continue
    return None
