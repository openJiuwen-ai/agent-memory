# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Discovery file, liveness probe and explicit startup for the local service (F17 D2/D6).

Deliberately avoids kernel assembly so short-lived host hooks can import it and fail
fast. The only project imports are the small error module and the file-lock helper.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from jiuwen_memory_entry.local.locks import file_lock

_SWARM_OWNER = "swarm-owner.json"
_SWARM_SESSION = "worker-session.json"
_WORKER_CLIENT = "_JIUWEN_MEMORY_WORKER_CLIENT"
_SWARM_GENERATION = "_JIUWEN_MEMORY_SWARM_GENERATION"
PROTOCOL_VERSION = 1
_HEALTH_PATH = "/local/health"
_ENV_NAME = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-|\})")
_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "SYSTEMROOT",
    "WINDIR",
    "APPDATA",
    "LOCALAPPDATA",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "COMSPEC",
    "PATHEXT",
    "SYSTEMDRIVE",
)
_DETACHED_ENV = "JIUWEN_MEMORY_DETACHED"


class ServiceUnavailable(RuntimeError):
    """The service could not be reached or started; callers degrade or retry."""


@dataclass(frozen=True)
class Discovery:
    """Contents of ``run/service.json``."""

    pid: int
    port: int
    protocol: int
    instance_nonce: str
    home: str
    started_at: float
    detached: str = "session"
    # A per-call receipt, intentionally absent from payload() and service.json.
    started_by_worker: bool = False

    def payload(self) -> dict:
        return {
            "pid": self.pid,
            "port": self.port,
            "protocol": self.protocol,
            "instance_nonce": self.instance_nonce,
            "home": self.home,
            "started_at": self.started_at,
            "detached": self.detached,
        }

    @classmethod
    def parse(cls, data: object) -> Discovery | None:
        if not isinstance(data, dict):
            return None
        try:
            return cls(
                pid=int(data["pid"]),
                port=int(data["port"]),
                protocol=int(data["protocol"]),
                instance_nonce=str(data["instance_nonce"]),
                home=str(data["home"]),
                started_at=float(data["started_at"]),
                detached=str(data.get("detached", "session")),
            )
        except (KeyError, TypeError, ValueError):
            return None


def read_discovery(home) -> Discovery | None:
    """Read the discovery file; ``None`` when absent, unreadable or malformed."""
    try:
        text = home.discovery_file.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        return Discovery.parse(json.loads(text))
    except ValueError:
        return None


def write_discovery(home, discovery: Discovery) -> None:
    """Atomically publish the discovery file (owner-only)."""
    home.run_dir.mkdir(parents=True, exist_ok=True)
    temporary = home.discovery_file.with_name(home.discovery_file.name + ".tmp")
    temporary.write_text(
        json.dumps(discovery.payload(), ensure_ascii=False, sort_keys=True), encoding="utf-8"
    )
    os.chmod(temporary, 0o600)
    os.replace(temporary, home.discovery_file)


def clear_discovery(home, *, nonce: str | None = None) -> None:
    """Remove the discovery file, optionally only when it still carries ``nonce``."""
    if nonce is not None:
        current = read_discovery(home)
        if current is not None and current.instance_nonce != nonce:
            return
    try:
        home.discovery_file.unlink()
    except FileNotFoundError:
        return


def canonical_home(path: str | os.PathLike) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def probe(discovery: Discovery, *, timeout: float = 0.5) -> bool:
    """Whether this discovery file still points at *our* service.

    A generic HTTP 200 is not enough (Review Focus 1): the endpoint must echo the
    data-directory path and the nonce written by the same process.
    """
    url = f"http://127.0.0.1:{discovery.port}{_HEALTH_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            if response.status != 200:
                return False
            body = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(body, dict):
        return False
    if body.get("instance_nonce") != discovery.instance_nonce:
        return False
    return canonical_home(body.get("home", "")) == canonical_home(discovery.home)


def live_discovery(home) -> Discovery | None:
    """The discovery file when it still points at a running service."""
    discovery = read_discovery(home)
    if discovery is None or canonical_home(discovery.home) != home.canonical:
        return None
    return discovery if probe(discovery) else None


def _confirm_stopping(home, instance: Discovery) -> bool:
    """A draining listener still proves identity, but is never available to clients."""
    if instance.pid <= 0 or not instance.instance_nonce:
        return False
    if canonical_home(instance.home) != home.canonical:
        return False
    url = f"http://127.0.0.1:{instance.port}{_HEALTH_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=1):
            return False
    except urllib.error.HTTPError as exc:
        with exc:
            if exc.code != 503:
                return False
            try:
                body = json.loads(exc.read())
            except (OSError, ValueError):
                return False
    except OSError:
        return False
    if not isinstance(body, dict) or body.get("error") != "Stopping":
        return False
    return (
        body.get("pid") == instance.pid
        and body.get("instance_nonce") == instance.instance_nonce
        and body.get("home") == home.canonical
    )


def is_dedicated_swarm_home(home) -> bool:
    """Distinguish a dedicated home from a temporary Worker session."""
    return (home.run_dir / _SWARM_OWNER).is_file()


def _swarm_managed(home) -> bool:
    """Recognize a dedicated home or one temporarily owned by a Worker."""
    worker = home.run_dir / "swarm-worker.lock"
    if is_dedicated_swarm_home(home):
        return True
    if not worker.is_file() and not (home.run_dir / _SWARM_SESSION).is_file():
        return False
    from jiuwen_memory_entry.local._swarm import _held

    # A service that faults before its Worker must not be replaced by a detached
    # process on the next Provider retry. A stopped Worker leaves no held lock.
    return _held(home, "swarm-worker.lock") or (
        (home.run_dir / _SWARM_SESSION).is_file() and _held(home, "local-server.lock")
    )


def service_env(home) -> dict[str, str]:
    """Environment for the service process.

    Only variables the service configuration itself references are inherited from the
    launcher, plus a small bootstrap allowlist. Whoever starts the service therefore
    cannot decide the model or behaviour by exporting unrelated variables.
    """
    env = {name: os.environ[name] for name in _ENV_ALLOWLIST if name in os.environ}
    try:
        text = home.service_config.read_text(encoding="utf-8")
    except OSError:
        text = ""
    for name in sorted(set(_ENV_NAME.findall(text))):
        if name in os.environ:
            env[name] = os.environ[name]
    if _swarm_managed(home):
        from jiuwen_memory_entry.local.scan import capture_host_homes

        env.update(capture_host_homes())
        env["JIUWEN_MEMORY_HOME"] = str(home.root.resolve())
    # Even a variable referenced by service.yaml cannot supply a launch ticket.
    env.pop(_SWARM_GENERATION, None)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _recorded_interpreter(home, *, for_matching=False) -> str:
    try:
        recorded = home.interpreter_file.read_text(encoding="utf-8").strip()
    except OSError:
        recorded = ""
    # Old packaged installs may have persisted the release's backend executable.
    if not for_matching and Path(recorded).stem.lower() in {"workswarm", "jiuwenswarm"}:
        recorded = ""
    return recorded


def _interpreter(home) -> str:
    return _recorded_interpreter(home) or sys.executable


def _windows() -> bool:
    return os.name == "nt"


def _service_interpreter(home) -> str:
    interpreter = Path(_interpreter(home))
    if _windows() and interpreter.name.lower() == "python.exe":
        windowless = interpreter.with_name("pythonw.exe")
        if windowless.is_file():
            return str(windowless)
    return str(interpreter)


def service_log_path(home) -> Path:
    return home.run_dir / "service.log"


def _service_log(home) -> int:
    """Append-only descriptor for the service's stderr, so a failed start is readable.

    Discarding it left "exited during startup (code 1)" with no way to see why; the log is
    owner-only because it can contain paths and configuration diagnostics.
    """
    path = service_log_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    return os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)


def _launch(
    home, *, detached: str, allow_systemd: bool = True, swarm_generation: str = ""
) -> tuple[subprocess.Popen | None, str, str | None]:
    """Return the launcher, detachment mode and optional transient unit name."""
    command = [
        sys.executable if swarm_generation else _service_interpreter(home),
        "-m",
        "jiuwen_memory_entry.local.service",
        str(home.root.absolute()),
    ]
    env = service_env(home)
    if swarm_generation:
        env[_SWARM_GENERATION] = swarm_generation
        # The old personal HTTP config can reference this exact user override.
        if is_dedicated_swarm_home(home) and "MEMORY_USER_ID" in os.environ:
            env["MEMORY_USER_ID"] = os.environ["MEMORY_USER_ID"]
        if _windows():
            executable = Path(command[0])
            venv = executable.parent.parent / "pyvenv.cfg"
            if venv.is_file():
                home_line = next((line for line in venv.read_text(encoding="utf-8").splitlines()
                                  if line.partition("=")[0].strip().lower() == "home"), "")
                base = Path(home_line.partition("=")[2].strip()) / executable.name
                if not base.is_absolute() or not base.is_file():
                    raise ServiceUnavailable(
                        "Cannot locate the managed LocalServer base interpreter"
                    )
                env["__PYVENV_LAUNCHER__"] = str(executable)
                command[0] = str(base)
    env[_DETACHED_ENV] = detached
    log = _service_log(home)
    kwargs: dict = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": log,
        "close_fds": True,
    }
    try:
        return _spawn(home, command, kwargs, detached, allow_systemd)
    finally:
        os.close(log)


def _spawn(home, command, kwargs, detached, allow_systemd):
    env = kwargs["env"]
    if _windows():
        detached_flag = (
            subprocess.CREATE_NO_WINDOW if _swarm_managed(home) else subprocess.DETACHED_PROCESS
        )
        flags = detached_flag | subprocess.CREATE_BREAKAWAY_FROM_JOB
        try:
            return subprocess.Popen(command, creationflags=flags, **kwargs), detached, None
        except OSError:
            degraded = subprocess.Popen(command, creationflags=detached_flag, **kwargs)
            return degraded, "degraded", None
    systemd_run = (
        shutil.which("systemd-run")
        if allow_systemd and sys.platform.startswith("linux")
        else None
    )
    if systemd_run:
        # A transient user unit escapes the host's session/cgroup; ``--scope`` would
        # keep it inside the launcher's cgroup and defeat detachment.
        env[_DETACHED_ENV] = "systemd"
        unit = f"jiuwen-memory-{home.root.name or 'local'}-{secrets.token_hex(4)}.service"
        # systemd starts the service separately, without the launcher's stderr.
        log_path = str(service_log_path(home).absolute()).replace("%", "%%")
        launched = subprocess.Popen(
            [
                systemd_run, "--user", "--collect", "--quiet", "--unit", unit,
                f"--property=StandardError=append:{log_path}", "--", *command,
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=kwargs["stderr"],
            close_fds=True,
        )
        return launched, "systemd", unit
    return subprocess.Popen(command, start_new_session=True, **kwargs), detached, None


def ensure_service(
    home, *, timeout: float = 120.0, allow_start: bool = False,
    swarm_worker: ExitStack | None = None,
    swarm_process: Callable[[subprocess.Popen], None] | None = None,
) -> Discovery:
    """Return a live service or raise ServiceUnavailable by default (D6).

    Reserve allow_start=True for an explicit user start or restart. Ordinary
    clients, including older adapters, must never launch a replacement service.
    Authorized starters re-check liveness under the start lock before launching.

    With the Worker's ExitStack, borrow an existing standalone service unchanged
    or bind only a newly started instance (started_by_worker=True). Closing the
    stack only signals shutdown.
    The Worker must wait for the original process within its own exit deadline.
    """
    if swarm_worker is not None:
        if not isinstance(swarm_worker, ExitStack):
            raise TypeError("swarm_worker must be a contextlib.ExitStack")
        from jiuwen_memory_entry.local._swarm import _bind_worker

        if swarm_process is None:
            return _bind_worker(home, swarm_worker, timeout=timeout)
        return _bind_worker(home, swarm_worker, timeout=timeout, process_started=swarm_process)
    if swarm_process is not None:
        raise TypeError("swarm_process requires a Swarm Worker ownership stack")
    discovery = live_discovery(home)
    if discovery is not None:
        return discovery
    if allow_start is not True:  # Values such as "false" must not authorize startup.
        raise ServiceUnavailable(
            "no live memory service found. Run `jiuwen-memory service start` "
            "or start JiuwenSwarm before retrying."
        )
    # Reject immediately while a Worker owns startup. Recheck after any lock wait.
    if os.environ.get(_WORKER_CLIENT) or _swarm_managed(home):
        raise ServiceUnavailable("the memory service is starting or stopping")
    deadline = time.monotonic() + timeout
    with file_lock(
        home.start_lock,
        timeout=max(timeout, 1.0),
        conflict_message="another process is already starting the memory service",
    ):
        discovery = live_discovery(home)
        if discovery is not None:
            return discovery
        if _swarm_managed(home):
            raise ServiceUnavailable("the memory service is starting or stopping")
        return _start_locked(home, deadline, timeout)


def _start_locked(
    home, deadline: float, timeout: float, *, swarm_generation: str = "",
    process_started: Callable[[subprocess.Popen], None] | None = None,
) -> Discovery:
    """Launch under the home start lock, after checking the caller's launch policy."""
    # A draining standalone service no longer probes as live, but still owns
    # its discovery record until it finishes closing the runtime.
    with file_lock(
        home.run_dir / "local-server.lock", timeout=0.1,
        conflict_message="the memory service is starting or stopping",
    ):
        clear_discovery(home)
    detached = "session"
    allow_systemd = not swarm_generation
    while time.monotonic() < deadline:
        process, detached, unit = _launch(
            home, detached=detached, allow_systemd=allow_systemd, swarm_generation=swarm_generation
        )
        if process is not None and process_started is not None:
            process_started(process)
        discovery = _wait_ready(home, process, deadline)
        if discovery is not None:
            if detached == "degraded":
                write_discovery(
                    home,
                    Discovery(
                        **{**discovery.payload(), "detached": "degraded"},
                    ),
                )
                discovery = read_discovery(home) or discovery
            return discovery
        if process is not None and process.poll() is not None:
            code = process.returncode
            if unit is not None and code == 0:
                # The launcher handed off to systemd. Wait for that unit, not a second launch.
                discovery = _wait_ready(home, None, deadline, unit=unit)
                if discovery is not None:
                    return discovery
                break
            if detached == "systemd":
                # The image has systemd-run but no usable user bus; fall back to
                # a normal detached process instead of failing the whole start.
                allow_systemd = False
                detached = "session"
                continue
            raise ServiceUnavailable(
                f"memory service exited during startup (code {code}); "
                f"see {service_log_path(home)}"
            )
    raise ServiceUnavailable(
        f"memory service did not become ready within {timeout:.0f}s: {home.discovery_file}; "
        f"see {service_log_path(home)}"
    )


def _unit_stopped(unit: str, remaining: float) -> bool:
    """Only a confirmed terminal state ends the wait. The user bus may be unavailable."""
    systemctl = shutil.which("systemctl")
    if systemctl is None:
        return False
    try:
        result = subprocess.run(
            [systemctl, "--user", "is-active", unit],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
            timeout=min(remaining, 1.0),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.stdout.strip() in (b"failed", b"inactive")


def _wait_ready(home, process, deadline: float, *, unit: str | None = None) -> Discovery | None:
    next_check = 0.0
    now = time.monotonic()
    while now < deadline:
        discovery = live_discovery(home)
        if discovery is not None:
            return discovery
        if process is not None and process.poll() is not None:
            return None
        if unit is not None and now >= next_check:
            if _unit_stopped(unit, deadline - now):
                raise ServiceUnavailable(
                    f"systemd unit {unit} stopped during startup; see {service_log_path(home)}"
                )
            next_check = now + 1.0
        time.sleep(0.05)
        now = time.monotonic()
    return None
