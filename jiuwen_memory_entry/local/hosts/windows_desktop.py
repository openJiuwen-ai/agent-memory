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


def _registrations(host: str) -> Iterator[tuple[str, str]]:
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
                                yield _value(key, "InstallLocation"), _value(key, "DisplayIcon")
                        except OSError:
                            continue
            except OSError:
                continue


def _local_path(path: Path) -> bool:
    # Extended-length local drive names also start with two backslashes.
    drive = path.drive.removeprefix("\\\\?\\").casefold()
    return path.is_absolute() and not drive.startswith(("\\", "unc\\"))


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


def _registered_paths(host: str) -> Iterator[Path]:
    product, _ = _PRODUCTS[host]
    name = f"{product}.exe"
    for directory, icon in _registrations(host):
        paths = [Path(directory.strip('"')) / name] if directory else []
        icon = re.sub(r",\s*-?\d+$", "", icon.strip().strip('"')).strip().strip('"')
        if icon and Path(icon).name.casefold() == name.casefold():
            paths.append(Path(icon))
        for path in paths:
            try:
                if _local_path(path):
                    real = path.resolve()
                    if _local_path(real) and real.is_file():
                        yield real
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
    for exe in _registered_paths(host):
        try:
            expected = {"workbuddy": ".workbuddy", "codebuddy": ".codebuddy"}.get(host)
            if expected and not _edition_package(exe.parent, expected):
                continue
            return exe
        except (OSError, ValueError, RuntimeError):
            continue
    return None
