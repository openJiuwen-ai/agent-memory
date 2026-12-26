# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Optional lifetime binding for a single Local service instance.

The Worker keeps an OS lock across front-end reconnects. Closing it or losing the
process requests shutdown. A random generation binds the acknowledgement to that
Worker, and the discovery nonce identifies the exact service, including reloads.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import secrets
import sys
import time
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from jiuwen_memory_entry.core.config_loader import load_layer
from jiuwen_memory_entry.local import discovery
from jiuwen_memory_entry.local.discovery import (
    _SWARM_OWNER,
    _SWARM_SESSION,
    _WORKER_CLIENT,
    _start_locked,
    _swarm_managed,
)
from jiuwen_memory_entry.local.home import MemoryHome, _write_private
from jiuwen_memory_entry.local.locks import acquire_file_lock, file_lock, release_file_lock

logger = logging.getLogger(__name__)


class _WorkerStopped(discovery.ServiceUnavailable):
    """The session fence failed, independently of HTTP availability."""


def _read(home: MemoryHome, name: str) -> dict:
    path = home.run_dir / name
    deadline = time.monotonic() + 1.0
    while True:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            break
        except FileNotFoundError:
            return {}
        except PermissionError as exc:
            # Unlike os.replace, the Windows C runtime can report a sharing
            # violation on open as EACCES without the underlying WinError.
            code = getattr(exc, "winerror", None)
            denied = os.name == "nt" and code is None and exc.errno == errno.EACCES
            if (code not in {5, 32} and not denied) or time.monotonic() >= deadline:
                raise
            time.sleep(0.025)
    if not isinstance(data, dict):
        raise ValueError("invalid Swarm lifecycle record")
    if name == _SWARM_SESSION and (
        not isinstance(data.get("generation"), str) or not data["generation"]
    ):
        raise ValueError("invalid Worker identity")
    return data


def _held(home: MemoryHome, name: str) -> bool:
    from jiuwen_memory.api import ConflictError

    # A simultaneous probe briefly holds the same lock. Yield once before reporting busy.
    for attempt in range(2):
        try:
            with file_lock(home.run_dir / name):
                return False
        except ConflictError:
            if not attempt:
                time.sleep(0)
    return True


def _owner(home: MemoryHome) -> str:
    """A process ID is diagnostic only. Never signal or trust a recycled PID."""
    return _read(home, _SWARM_SESSION).get("generation", "")


def _worker_alive(home: MemoryHome, generation: str) -> bool:
    if not generation or not _held(home, "swarm-worker.lock"):
        return False
    return _owner(home) == generation


def _bridge_lock(instance: discovery.Discovery) -> str:
    """Limit a borrowed service's exit signal to bridges running this packaged EXE."""
    if not getattr(sys, "frozen", False):
        return ""
    executable = discovery.canonical_home(sys.executable)
    scope = f"{executable}\0{instance.instance_nonce}".encode()
    return f"bridge-{hashlib.sha256(scope).hexdigest()[:32]}.lock"


def _bridge_retired(home: MemoryHome, name: str) -> bool:
    # No lock file means this binary has never borrowed this service. A matching
    # file with a released lock also fences retries from a host's cached config.
    return bool(name and (home.run_dir / name).exists() and not _held(home, name))


def _check_connection(home: MemoryHome, generation: str = "") -> str:
    """Fence late CLI, scan and Portal workers, including across a restart."""
    generation = generation or os.environ.get(_WORKER_CLIENT, "")
    if not generation and not _swarm_managed(home):
        return ""
    generation = generation or _owner(home)
    if not _worker_alive(home, generation):
        raise _WorkerStopped("the Swarm Worker is no longer accepting connections")
    return generation


def _publish_swarm(home, generation, nonce, state, **details):
    _write_private(home.run_dir / "swarm-result.json", json.dumps({
        "generation": generation, "instance_nonce": nonce, "state": state, **details,
    }))


def _await_ready(home, generation, instance, deadline) -> None:
    read_error = None
    while time.monotonic() < deadline:
        try:
            if not _held(home, "local-server.lock"):
                raise discovery.ServiceUnavailable("memory service exited during Worker startup")
            status = _read(home, "swarm-result.json")
        except (OSError, ValueError) as exc:
            read_error = exc
            time.sleep(0.05)
            continue
        if (
            status.get("generation") == generation
            and status.get("instance_nonce") == instance.instance_nonce
        ):
            if status.get("state") == "ready":
                return
            if status.get("state") in {"closed", "failed"}:
                raise discovery.ServiceUnavailable("memory service stopped during Worker startup")
        time.sleep(0.05)
    raise discovery.ServiceUnavailable("service did not acknowledge this Worker") from read_error


def _reserve_launch(home: MemoryHome, generation: str) -> None:
    """Serialize the ticket with direct login starts that bypass start_lock."""
    from jiuwen_memory.api import ConflictError

    try:
        with file_lock(home.run_dir / "local-server.lock", timeout=0.1):
            if discovery.live_discovery(home) is not None:
                raise discovery.ServiceUnavailable("cannot adopt a running memory service")
            _write_private(home.run_dir / _SWARM_SESSION, json.dumps({
                "home": home.canonical, "generation": generation, "pid": os.getpid(),
            }))
    except ConflictError as exc:
        raise discovery.ServiceUnavailable("cannot adopt a running memory service") from exc


def _validate_storage(home: MemoryHome, settings: dict) -> None:
    """Only the verified 0.2.2 stores may live outside the dedicated home."""
    from jiuwen_memory_entry.local.swarm_legacy_storage import bound_paths

    root = home.root.resolve()
    for directory in (home.run_dir, home.data_dir, home.installs_dir, root / "documents"):
        if directory.resolve() != root / directory.name:
            raise discovery.ServiceUnavailable("Swarm storage cannot redirect to another directory")
    api = settings["memory_api"]
    if not api.get("markdown_store", {}).get("default", {}).get("params", {}).get("root"):
        raise discovery.ServiceUnavailable("Swarm requires a dedicated Markdown directory")
    legacy = bound_paths(home, settings)
    for kind, group in api.items():
        if not isinstance(group, dict):
            continue
        for name, spec in group.items():
            params = spec.get("params") if isinstance(spec, dict) else None
            if not isinstance(params, dict):
                continue
            if kind == "markdown_store":
                documents = Path(params.get("root", ""))
                expected = legacy.get((kind, name), root / "documents")
                if not documents.is_absolute() or documents.resolve() != expected:
                    raise discovery.ServiceUnavailable("unexpected Swarm Markdown directory")
            if "db_path" in params:
                database = Path(params["db_path"])
                if (kind, name) in legacy and kind != "markdown_store":
                    if not database.is_absolute() or database.resolve() != legacy[kind, name]:
                        raise discovery.ServiceUnavailable("unexpected legacy Swarm database")
                    continue
                if not database.is_absolute() or root / "data" not in database.resolve().parents:
                    raise discovery.ServiceUnavailable("Swarm databases must use <home>/data")


def _bind_worker(
    home: MemoryHome, worker: ExitStack, *, timeout: float, process_started=None,
) -> discovery.Discovery:
    """Borrow a live standalone instance or start a new process bound to this Worker."""
    if not home.service_config.is_file():
        raise discovery.ServiceUnavailable("initialize the Local service first")
    dedicated = (home.run_dir / _SWARM_OWNER).is_file()
    if process_started is not None and not dedicated:
        raise discovery.ServiceUnavailable("initialize a dedicated Swarm memory home first")
    if dedicated and _read(home, _SWARM_OWNER).get("home") != home.canonical:
        raise discovery.ServiceUnavailable("Swarm home identity does not match")
    deadline = time.monotonic() + timeout
    with file_lock(home.start_lock, timeout=timeout):
        existing = discovery.live_discovery(home)
        if existing is not None and not _swarm_managed(home):
            # A legacy host config can invoke the Swarm executable even though
            # the service is independent. Never attach a stop action to that service.
            bridge = _bridge_lock(existing)
            if bridge:
                worker.enter_context(file_lock(home.run_dir / bridge, timeout=1.0))
            return existing
        descriptor = acquire_file_lock(
            home.run_dir / "swarm-worker.lock", timeout=0.1,
            conflict_message="a Swarm Worker already manages this home",
        )
        ownership = ExitStack()
        ownership.callback(release_file_lock, descriptor)
        generation = secrets.token_hex(16)
        try:
            if dedicated:
                _validate_storage(home, load_layer(str(home.service_config)))
            _reserve_launch(home, generation)
            if process_started is not None:
                worker.callback(ownership.close)
                instance = _start_locked(
                    home, deadline, timeout, swarm_generation=generation,
                    process_started=process_started,
                )
            else:
                instance = _start_locked(home, deadline, timeout, swarm_generation=generation)
            _await_ready(home, generation, instance, deadline)
            if process_started is None:
                worker.callback(ownership.close)
            return replace(instance, started_by_worker=True)
        except BaseException:
            ownership.close()
            try:
                if not _held(home, "local-server.lock") and _owner(home) == generation:
                    (home.run_dir / _SWARM_SESSION).unlink(missing_ok=True)
            except (OSError, ValueError) as exc:
                logger.warning("Could not verify failed launch ticket (%s)", type(exc).__name__)
            raise
