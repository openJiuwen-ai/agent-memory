# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded macOS application metadata discovery for local host probes."""

from __future__ import annotations

import os
import plistlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jiuwen_memory_entry.local.scan import PathView

MAX_INFO_PLIST_BYTES = 1024 * 1024


@dataclass(frozen=True)
class MacApplication:
    """A validated application bundle and its declared executable."""

    bundle: Path
    executable: Path
    bundle_id: str


def application_roots() -> tuple[Path, ...]:
    """Standard user and machine application roots on macOS."""
    if sys.platform != "darwin" or os.environ.get("JIUWEN_MACOS_APP_SCAN") == "0":
        return ()
    roots = (Path("/Applications"), Path.home() / "Applications")
    approved = []
    for root in roots:
        try:
            if root.is_dir() and root.absolute() == root.resolve(strict=True):
                approved.append(root)
        except (OSError, RuntimeError):
            continue
    return tuple(approved)


def _bundle_application(
    view: PathView,
    bundle: Path,
    bundle_ids: frozenset[str],
) -> MacApplication | None:
    try:
        if bundle.is_symlink() or not bundle.is_dir():
            return None
        real = bundle.resolve(strict=True)
        if not real.is_relative_to(bundle.parent.resolve()):
            return None
    except (OSError, RuntimeError):
        return None
    contents = real / "Contents"
    try:
        if contents.is_symlink() or not contents.is_dir():
            return None
        info = contents / "Info.plist"
        metadata = info.resolve(strict=True)
        if (
            info.is_symlink()
            or not metadata.is_relative_to(real)
            or not metadata.is_file()
        ):
            return None
        with metadata.open("rb") as stream:
            raw = stream.read(MAX_INFO_PLIST_BYTES + 1)
        if len(raw) > MAX_INFO_PLIST_BYTES:
            raise ValueError(
                f"Info.plist exceeds {MAX_INFO_PLIST_BYTES} bytes"
            )
        data = plistlib.loads(raw)
    except Exception as exc:  # noqa: BLE001 - isolate untrusted metadata from the scan
        info = real / "Contents" / "Info.plist"
        view.record_skip(f"{info}: {exc}")
        return None
    if not isinstance(data, dict):
        return None
    bundle_id = data.get("CFBundleIdentifier")
    executable_name = data.get("CFBundleExecutable")
    if (
        not isinstance(bundle_id, str)
        or bundle_id not in bundle_ids
        or not isinstance(executable_name, str)
    ):
        return None
    if not executable_name or Path(executable_name).name != executable_name:
        return None
    try:
        executable = (real / "Contents" / "MacOS" / executable_name).resolve(strict=False)
        if (
            not executable.is_relative_to(real)
            or not executable.is_file()
            or not executable.stat().st_mode & 0o111
        ):
            return None
    except (OSError, RuntimeError) as exc:
        view.record_skip(
            f"{real / 'Contents' / 'MacOS' / executable_name}: {exc}"
        )
        return None
    return MacApplication(real, executable, bundle_id)


def find_applications(
    view: PathView,
    bundle_ids: tuple[str, ...],
) -> tuple[MacApplication, ...]:
    """Find matching top-level application bundles inside authorized metadata roots."""
    expected = frozenset(bundle_ids)
    if not expected:
        return ()
    matches: list[MacApplication] = []
    seen: set[Path] = set()
    for root in view.metadata_roots:
        for bundle in view.list_metadata_dir(root):
            if bundle.suffix != ".app":
                continue
            found = _bundle_application(view, bundle, expected)
            if found is not None and found.bundle not in seen:
                seen.add(found.bundle)
                matches.append(found)
    return tuple(matches)
