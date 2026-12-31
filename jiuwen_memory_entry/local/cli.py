# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""``jiuwen-memory`` command line: init, service lifecycle and host installation.

Other subcommands (``connect``, ``hook``, ``op``, ``task``, ``migrate``, ``space``)
register themselves through :func:`register_subcommand` from their own modules.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import suppress
from copy import copy
from pathlib import Path

from jiuwen_memory.api import ConflictError, ValidationError
from jiuwen_memory_entry.local.client import SYNC_REQUEST_TIMEOUT, ServiceClient
from jiuwen_memory_entry.local.discovery import (
    ServiceUnavailable,
    _confirm_stopping,
    _interpreter,
    _swarm_managed,
    clear_discovery,
    ensure_service,
    live_discovery,
    read_discovery,
)
from jiuwen_memory_entry.local.home import (
    DEFAULT_MODEL,
    MemoryHome,
    ModelSettings,
    default_document_root,
    init_home,
    resolve_home,
)
from jiuwen_memory_entry.local.hosts.registry import HOOK_HOSTS, HOST_NAMES, HOSTS, SYNC_HOSTS
from jiuwen_memory_entry.local.install import (
    CAPTURES,
    cleanup_dsh_records,
    connect,
    disconnect,
    dsh_record_cleanup_plan,
)

_BUILDERS: dict[str, Callable[[argparse.ArgumentParser], None]] = {}
_STATUS_STOP_TIMEOUT = 30.0


def register_subcommand(name: str, builder: Callable[[argparse.ArgumentParser], None]) -> None:
    """Add a subcommand to the shared parser (used by the other local modules)."""
    _BUILDERS[name] = builder


def _home(args) -> MemoryHome:
    if getattr(args, "home", None):
        return MemoryHome(Path(args.home).expanduser())
    return resolve_home()


def _out(message: str) -> None:
    """CLI 的 stdout 唯一出口：用户可见结果，不是日志（G.LOG.02）。"""
    sys.stdout.buffer.write(f"{message}\n".encode())
    sys.stdout.buffer.flush()


def _err(message: str) -> None:
    """CLI 的 stderr 唯一出口：失败原因与诊断。"""
    sys.stderr.buffer.write(f"{message}\n".encode())
    sys.stderr.buffer.flush()


def _executable(name: str) -> str:
    """Resolve an external command to an absolute path (G.EDV.05)."""
    path = shutil.which(name)
    if path is None:
        raise FileNotFoundError(name)
    return path


def _not_initialized(home: MemoryHome) -> int:
    _out(f"not initialized: {home.service_config} is missing; run `jiuwen-memory init`")
    return 1


def _run_portal(args) -> int:
    from jiuwen_memory_entry.local.portal_agents import operator_url

    home = _home(args)
    if not home.service_config.is_file():
        return _not_initialized(home)
    _out(operator_url(home))
    return 0


# -- init ------------------------------------------------------------------- #


def _init_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--home", help="data directory (defaults to JIUWEN_MEMORY_HOME)")
    parser.add_argument(
        "--document-root",
        default=str(default_document_root()),
        help="Markdown document directory owned by the service",
    )
    parser.add_argument("--org", default="local")
    parser.add_argument("--space", default="default")
    parser.add_argument("--llm-base-url", default=DEFAULT_MODEL.llm_base_url)
    parser.add_argument("--llm-model", default=DEFAULT_MODEL.llm_model)
    parser.add_argument(
        "--llm-api-key-ref",
        default=DEFAULT_MODEL.llm_api_key_ref,
        help="environment reference such as env:NAME (never the key itself)",
    )
    parser.add_argument("--embedder-base-url", default=DEFAULT_MODEL.embedder_base_url)
    parser.add_argument("--embedder-model", default=DEFAULT_MODEL.embedder_model)
    parser.add_argument(
        "--embedder-api-key-ref",
        default=DEFAULT_MODEL.embedder_api_key_ref,
        help="environment reference such as env:NAME (never the key itself)",
    )
    parser.add_argument("--force", action="store_true", help="overwrite an existing configuration")


def _run_init(args) -> int:
    home = _home(args)
    init_home(
        home,
        document_root=Path(args.document_root),
        model=ModelSettings(
            llm_base_url=args.llm_base_url,
            llm_model=args.llm_model,
            llm_api_key_ref=args.llm_api_key_ref,
            embedder_base_url=args.embedder_base_url,
            embedder_model=args.embedder_model,
            embedder_api_key_ref=args.embedder_api_key_ref,
        ),
        org=args.org,
        space=args.space,
        force=args.force,
    )
    _out(f"initialized: {home.service_config}")
    _out(
        "model keys are references; export the named variables in the service environment "
        "before starting it"
    )
    _out('run "jiuwen-memory service start" or start JiuwenSwarm before connecting agents')
    if not sys.stdin.isatty():
        _out('run "jiuwen-memory scan" to find and connect local agents')
        return 0
    return _run_scan(_scan_run_namespace(home))


# -- service ---------------------------------------------------------------- #


def _service_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--home")
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("start", "restart", "stop", "status", "ensure", "install"):
        command = sub.add_parser(action)
        command.add_argument("--home")
        if action == "stop":
            command.add_argument("--force", action="store_true")


def _run_service(args) -> int:
    home = _home(args)
    action = args.action
    if action != "install" and not home.service_config.exists():
        return _not_initialized(home)
    if action in ("start", "restart"):
        if action == "restart":
            stop_status = _stop(home, force=False)
            if stop_status != 0:
                return stop_status
        discovery = ensure_service(home, allow_start=True)
        _out(f"running: pid={discovery.pid} port={discovery.port} home={home.root}")
        return 0
    if action == "stop":
        return _stop(home, force=args.force)
    # Older DSH integrations call "ensure" in the background. Never start on their behalf.
    if action in ("status", "ensure"):
        discovery = live_discovery(home)
        if discovery is None:
            if action == "status":
                instance = read_discovery(home)
                if instance is not None and _confirm_stopping(home, instance):
                    _out(f"stopping: pid={instance.pid} home={home.root}")
                    return 1
            _out(f"not running (home={home.root})")
            return 1
        _out(
            f"running: pid={discovery.pid} port={discovery.port} "
            f"protocol={discovery.protocol} detached={discovery.detached}"
        )
        return 0
    if action == "install":
        return _install(home)
    return 2


def _stop(home: MemoryHome, *, force: bool) -> int:
    from jiuwen_memory_entry.local._swarm import _held

    discovery = read_discovery(home)
    if not home.run_dir.is_dir() or not _held(home, "local-server.lock"):
        if discovery is not None:
            clear_discovery(home, nonce=discovery.instance_nonce)
            _out("not running (stale discovery removed)")
        else:
            _out("not running")
        return 0
    if discovery is None:
        raise ConflictError(message="service lock held without discovery; no signal sent")
    managed = _swarm_managed(home)
    if managed:
        if _held(home, "swarm-worker.lock"):
            raise ConflictError(message="stop the managed memory service from the Swarm Worker")
        if not force:
            raise ConflictError(message="service is stopping; use --force only if it is stuck")

    # A stopping listener still proves identity. Only the runtime lock tells us
    # when the old service has finished closing storage and a restart is safe.
    live = None if managed else live_discovery(home)
    if live is None and not _confirm_stopping(home, discovery):
        raise ConflictError(message="cannot verify the stopping service; no signal sent")
    if (live is not None and live != discovery) or read_discovery(home) != discovery:
        raise ConflictError(message="service changed during stop; no signal sent")
    if live is not None or force:
        _signal_service(discovery.pid, force=force)
    deadline = time.monotonic() + _STATUS_STOP_TIMEOUT
    while time.monotonic() < deadline:
        if not _held(home, "local-server.lock"):
            _out("stopped")
            return 0
        time.sleep(0.2)
    _out("service did not stop; retry with --force")
    return 1


def _signal_service(pid: int, *, force: bool) -> None:
    if os.name == "nt":
        taskkill = _executable("taskkill")
        subprocess.run(
            [taskkill, "/PID", str(pid), *(["/F"] if force else [])],
            check=False,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)


def _install(home: MemoryHome) -> int:
    """Register the service for login auto-start (best effort, no privilege escalation)."""
    if not home.service_config.exists():
        return _not_initialized(home)
    interpreter = Path(_interpreter(home))
    arguments = [
        str(interpreter), "-m", "jiuwen_memory_entry.local.service", str(home.root.absolute())
    ]
    if sys.platform == "darwin":
        path = Path.home() / "Library" / "LaunchAgents" / "com.jiuwen.memory.plist"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as handle:
            plistlib.dump(
                {
                    "Label": "com.jiuwen.memory",
                    "ProgramArguments": [str(item) for item in arguments],
                    "RunAtLoad": True,
                },
                handle,
            )
        launchctl = _executable("launchctl")
        subprocess.run(
            [launchctl, "bootstrap", f"gui/{os.getuid()}", str(path)], check=False
        )
        _out(f"installed LaunchAgent: {path}")
        return 0
    if sys.platform.startswith("linux"):
        path = Path.home() / ".config" / "systemd" / "user" / "jiuwen-memory.service"
        path.parent.mkdir(parents=True, exist_ok=True)
        quoted = " ".join(_systemd_quote(item) for item in arguments)
        path.write_text(
            "[Unit]\n"
            "Description=Jiuwen Memory local service\n"
            "[Service]\n"
            f"ExecStart={quoted}\n"
            "Restart=on-failure\n"
            "[Install]\n"
            "WantedBy=default.target\n",
            encoding="utf-8",
        )
        systemctl = _executable("systemctl")
        subprocess.run([systemctl, "--user", "daemon-reload"], check=False)
        subprocess.run([systemctl, "--user", "enable", "--now", "jiuwen-memory"], check=False)
        _out(f"installed systemd user unit: {path} (best effort)")
        return 0
    if os.name == "nt":
        command = " ".join(f'"{item}"' for item in arguments)
        schtasks = _executable("schtasks")
        subprocess.run(
            [
                schtasks,
                "/Create",
                "/F",
                "/SC",
                "ONLOGON",
                "/TN",
                "JiuwenMemory",
                "/TR",
                command,
            ],
            check=False,
        )
        _out("installed scheduled task: JiuwenMemory")
        return 0
    _out("service install is not supported on this platform")
    return 1


def _systemd_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


# -- connect / disconnect --------------------------------------------------- #


def _connect_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "host", choices=HOST_NAMES
    )
    parser.add_argument("--home")
    parser.add_argument(
        "--capture", choices=CAPTURES, default=None,
        help="automatic write policy; for JiuwenSwarm use the memory plugin switch",
    )
    parser.add_argument("--project")
    parser.add_argument("--org")
    parser.add_argument("--profile", default="")
    parser.add_argument("--edition", choices=("community", "enterprise"), default="")
    parser.add_argument("--scope", choices=("user", "project"), default="")
    parser.add_argument("--project-root", default="")
    hooks = parser.add_mutually_exclusive_group()
    hooks.add_argument("--hooks", dest="hooks", action="store_true", default=None)
    hooks.add_argument("--no-hooks", dest="hooks", action="store_false")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="accept automatic capture and plugin/hook prompts without interaction",
    )


def _run_connect(args) -> int:
    home = _home(args)
    if not home.service_config.exists():
        return _not_initialized(home)
    if args.host == "dsh" and args.profile in {"", "default"}:
        from jiuwen_memory_entry.local.hosts.dsh import profile_names
        from jiuwen_memory_entry.local.scan import (
            ProbeResult,
            _blocking_reason,
            _installs,
            load_scan_grant,
        )

        profiles = profile_names()
        if not profiles:
            _err("no connectable DSH profiles found")
            return 1
        failed = False
        suspended = 0
        for profile in profiles:
            one = copy(args)
            one.profile = profile
            detected = HOSTS["dsh"].instance(
                profile=profile,
                edition=args.edition,
                scope=args.scope,
                project_root=args.project_root,
            )
            result = ProbeResult(
                host="dsh",
                instance=detected,
                evidence=(),
                memory_roots=(),
                importable=(),
                state="found",
            )
            reason, install_id, message = _blocking_reason(
                _installs(home), result, load_scan_grant(home)
            )
            if reason == "suspended":
                suspended += 1
                message = f"{message}; reconnect with jiuwen-memory connect dsh --profile {profile}"
            if reason in {"ignored", "manual", "disconnected", "conflict", "suspended"}:
                _out(_dsh_connect_skipped_text(profile, reason, install_id, message))
                failed = failed or reason == "conflict"
                continue
            failed = _connect_one(one, home, update_scan=False) != 0 or failed
        return 1 if failed or suspended == len(profiles) else 0
    return _connect_one(args, home)


def _dsh_connect_skipped_text(
    profile: str, reason: str, install_id: str, message: str
) -> str:
    label = "conflict" if reason == "conflict" else "skipped"
    install = f" install={install_id}" if install_id else ""
    return f"{label}: dsh profile={profile}{install} ({message})".strip()


def _connect_one(args, home: MemoryHome, *, update_scan: bool = True) -> int:
    from jiuwen_memory_entry.local.install import (
        InstanceRef,
        replacement_check,
        select_installation,
    )

    if args.hooks is True:
        from jiuwen_memory_entry.local.hosts import CAPABILITIES

        capability = CAPABILITIES.get(args.host)
        if capability is not None and capability.auto_recall != "supported":
            _err(
                f"{args.host} auto recall/capture is {capability.auto_recall}; "
                "MCP works without --hooks"
            )
            return 3
    detected = HOSTS[args.host].instance(
        profile=args.profile,
        edition=args.edition,
        scope=args.scope,
        project_root=args.project_root,
    )
    capture = args.capture
    if capture is None:
        existing = select_installation(home, args.host, instance=InstanceRef(args.host, **detected))
        if existing is not None:
            capture = existing.capture
    args.capture = capture
    try:
        checked = replacement_check(
            home, args.host, InstanceRef(args.host, **detected)
        )
    except (OSError, ValueError) as exc:
        _err(str(exc))
        return 1
    replacements = checked.items if checked is not None and checked.known_residual else ()
    checked_token = checked.token if checked is not None else ""
    if checked is not None and not checked.known_residual:
        if not _confirm_replacement(args, checked):
            _out("skipped: replacement was not confirmed")
            return 1
        replacements = checked.items
    result = connect(
        home,
        args.host,
        capture=args.capture,
        project=args.project,
        org=args.org,
        hooks=args.hooks,
        profile=args.profile,
        edition=args.edition,
        scope=args.scope,
        project_root=args.project_root,
        confirm=_connect_confirm(args),
        restore_scan=update_scan,
        replacements=replacements,
        replacement_token=checked_token,
    )
    where = f" profile={args.profile}" if args.host == "dsh" else ""
    _out(f"{result.state}: install={result.install_id}{where} {result.message}".strip())
    return 0 if result.state == "complete" else 1


def _confirm_replacement(args, checked) -> bool:
    if args.yes or not sys.stdin.isatty():
        return False
    lines = ["Existing memory access configuration will be replaced:"]
    lines.extend(
        f"  [{item.layer}] {item.action} {item.name}: {item.path}"
        for item in checked.items
    )
    lines.append("Continue and connect to the current memory service?")
    return _ask("\n".join(lines), "replace and continue?", default=False)


def _connect_confirm(args):
    """Non-interactive automatic capture requires --yes."""
    if args.yes:
        return _auto_confirm
    if args.capture == "off" and not sys.stdin.isatty():
        return lambda _text: True
    return _confirm_capture


def _auto_confirm(text: str) -> bool:
    _out(text)
    return True


def _confirm_capture(text: str) -> bool:
    _out(text)
    if not sys.stdin.isatty():
        _out("non-interactive: pass --yes to continue")
        return False
    answer = input("continue? [y/N] ")
    return answer.strip().lower() in {"y", "yes"}


def _disconnect_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("install_id")
    parser.add_argument("--home")


def disconnect_command(home: MemoryHome, install_id: str) -> str:
    """A retry command for the original service, quoted for POSIX or PowerShell."""
    return (
        f"jiuwen-memory disconnect {_quote_shell_arg(install_id)} "
        f"--home {_quote_shell_arg(str(home.root.absolute()))}"
    )


def _run_disconnect(args) -> int:
    home = _home(args)
    kept = disconnect(home, args.install_id)
    _out(f"disconnected: {args.install_id}")
    incomplete = False
    for entry in kept:
        if entry.cleanup_status == "incomplete":
            incomplete = True
            _out(f"cleanup incomplete: {entry.path} {entry.section}")
        else:
            _out(f"kept (modified by user): {entry.path} {entry.section}")
    if incomplete:
        _out(_scan_command_hint(disconnect_command(home, args.install_id)))
        return 1
    return 0


def _cleanup_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("install_id")
    parser.add_argument("--home")


def _run_cleanup(args) -> int:
    home = _home(args)
    plan = dsh_record_cleanup_plan(home, args.install_id)
    if plan is None:
        _out("no old DSH installation records to clean")
        return 0
    _out(f"old DSH installation records for {args.install_id}:")
    for record_id in plan.record_ids:
        _out(f"  {record_id}")
    if not sys.stdin.isatty():
        _out("cancelled: interactive confirmation is required")
        return 1
    _out("the current connection and host configuration stay unchanged")
    if input("remove these records? [y/N] ").strip().lower() not in {"y", "yes"}:
        _out("cancelled: no records were removed")
        return 1
    failed = cleanup_dsh_records(home, args.install_id, plan.record_ids, plan.token)
    for record_id in failed:
        _out(f"cleanup incomplete: {record_id}")
    if failed:
        _out(_scan_command_hint(_cleanup_command(home, args.install_id)))
        return 1
    _out(f"cleaned {len(plan.record_ids)} old DSH installation record(s)")
    return 0


def _cleanup_command(home: MemoryHome, install_id: str) -> str:
    return (
        f"jiuwen-memory cleanup {_quote_shell_arg(install_id)} "
        f"--home {_quote_shell_arg(str(home.root.absolute()))}"
    )


# -- host hooks -------------------------------------------------------------- #


def _hook_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("host", choices=("codex",))
    parser.add_argument("event", choices=("UserPromptSubmit", "Stop"))
    parser.add_argument("--install")
    parser.add_argument("--home")
    parser.add_argument("--non-blocking", action="store_true",
                        help="return success on a no-op so Codex does not block the turn")


def _install_for_host(home: MemoryHome, host: str) -> str:
    from jiuwen_memory_entry.local.install import _load_install

    matches = []
    if home.installs_dir.is_dir():
        for record in sorted(home.installs_dir.glob("*/install.json")):
            install = _load_install(home, record.parent.name)
            if install is not None and install.host == host and install.state == "connected":
                matches.append(install.install_id)
    if len(matches) != 1:
        raise RuntimeError(
            f"expected exactly one connected {host} install, found {len(matches)}; "
            "pass --install"
        )
    return matches[0]


def _run_hook(args) -> int:
    from jiuwen_memory_adapter.codex import hooks as codex_hooks

    # Codex reserves exit 2 for a blocking decision. Preserve the CLI diagnostic mode.
    noop = 0 if args.non_blocking else 2
    payload = codex_hooks.read_payload(sys.stdin.buffer)
    event = codex_hooks.parse_event(args.event, payload)
    if event is None:
        return noop
    home = _home(args)
    try:
        install_id = args.install or _install_for_host(home, args.host)
        token = (home.installs_dir / install_id / "token").read_text(encoding="utf-8").strip()
        discovery = live_discovery(home)
        if discovery is None:
            return noop
        client = ServiceClient(discovery, token)
        body = {
            "host_session_id": event["host_session_id"],
            "turn_id": event["turn_id"],
            "prompt": event["prompt"],
        }
        if event["action"] == "recall":
            status, response = client.post("/local/hook/recall", body)
            if status != 200:
                return 1
            text = codex_hooks.render_recall(
                response.get("view"),
                list(response.get("candidates") or []),
                response.get("notice"),
            )
            if text:
                _out(json.dumps(codex_hooks.output(args.event, text), ensure_ascii=False))
            return 0
        body["answer"] = event["answer"]
        steps = codex_hooks.completed_steps(payload)
        if steps:
            body["steps"] = steps
        client.post("/local/hook/capture", body)
        return 0
    except Exception as exc:  # noqa: BLE001 - host must not crash on memory trouble
        _err(f"jiuwen-memory hook: {type(exc).__name__}: {exc}")
        return 1


# -- operation lookup -------------------------------------------------------- #


def _op_parser(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    show = actions.add_parser("show", help="show one frozen turn operation by local ID")
    show.add_argument("local_op_id")
    show.add_argument("--home")
    show.add_argument("--install", help="only try this install's token")


def _run_op(args) -> int:

    home = _home(args)
    try:
        discovery = ensure_service(home)
    except ServiceUnavailable as exc:
        _err(f"op show failed: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - service unavailable
        _err(f"op show failed: {type(exc).__name__}")
        return 1
    installs = (
        [args.install]
        if args.install
        else sorted(path.name for path in home.installs_dir.glob("*") if path.is_dir())
    )
    for install_id in installs:
        token_path = home.installs_dir / install_id / "token"
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        try:
            status, body = ServiceClient(discovery, token).post(
                "/local/op", {"local_op_id": args.local_op_id}
            )
        except Exception:  # noqa: BLE001 - try the next install
            continue
        if status == 200:
            _out(json.dumps(body, ensure_ascii=False))
            return 0
        if status != 404:
            _err(f"op show failed: HTTP {status} {body.get('error', '')}")
            return 1
    _err(f"unknown operation: {args.local_op_id}")
    return 1


# -- sync -------------------------------------------------------------------- #


def _sync_parser(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="sync_action", required=True)
    grant = actions.add_parser("grant", help="authorize host memory import")
    grant.add_argument("host", choices=SYNC_HOSTS)
    grant.add_argument("--install")
    grant.add_argument("--profile")
    grant.add_argument("--edition")
    grant.add_argument("--scope")
    grant.add_argument("--home")
    grant.add_argument("--dir", action="append", required=True)
    grant.add_argument("--types", default="profile,fact,daily_log")
    grant.add_argument("--sessions", action="store_true")
    grant.add_argument("--project")
    grant.add_argument("--mirror-deletes", action="store_true")
    grant.add_argument("--interval", type=int, default=0)
    grant.add_argument("--yes", action="store_true")
    run = actions.add_parser("run", help="import host memory once")
    run.add_argument("host", choices=SYNC_HOSTS)
    run.add_argument("--install")
    run.add_argument("--profile")
    run.add_argument("--edition")
    run.add_argument("--scope")
    run.add_argument("--home")
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--since")
    run.add_argument("--limit", type=int)
    run.add_argument("--mirror-deletes", action="store_true")
    run.add_argument("--yes", action="store_true")
    status = actions.add_parser("status")
    status.add_argument("host", choices=SYNC_HOSTS)
    status.add_argument("--install")
    status.add_argument("--profile")
    status.add_argument("--edition")
    status.add_argument("--scope")
    status.add_argument("--home")
    task = actions.add_parser("task", help="poll one background sync task")
    task.add_argument("host", choices=SYNC_HOSTS)
    task.add_argument("task_id")
    task.add_argument("--install")
    task.add_argument("--profile")
    task.add_argument("--edition")
    task.add_argument("--scope")
    task.add_argument("--home")
    for name in ("recheck",):
        action = actions.add_parser(name)
        action.add_argument("host", choices=SYNC_HOSTS)
        action.add_argument("--install")
        action.add_argument("--profile")
        action.add_argument("--edition")
        action.add_argument("--scope")
        action.add_argument("--home")
        action.add_argument("--op")
        action.add_argument("--yes", action="store_true")
    revoke = actions.add_parser("revoke", help="revoke sync authorization")
    revoke.add_argument("host", choices=SYNC_HOSTS)
    for name in ("--install", "--profile", "--edition", "--scope", "--home"):
        revoke.add_argument(name)
    revoke.add_argument("--delete", choices=("none", "current", "all"), default="none")
    revoke.add_argument("--yes", action="store_true")
    resolve = actions.add_parser("resolve")
    resolve.add_argument("host", choices=SYNC_HOSTS)
    resolve.add_argument("--install")
    resolve.add_argument("--profile")
    resolve.add_argument("--edition")
    resolve.add_argument("--scope")
    resolve.add_argument("--home")
    resolve.add_argument("--op", required=True)
    resolve.add_argument("--action", choices=("adopt", "abandon", "discard"), required=True)
    resolve.add_argument("--replace-choice", choices=("keep_old", "cleanup_old"))
    schedule = actions.add_parser("schedule")
    schedule.add_argument("host", choices=SYNC_HOSTS)
    schedule.add_argument("--install")
    schedule.add_argument("--profile")
    schedule.add_argument("--edition")
    schedule.add_argument("--scope")
    schedule.add_argument("--interval", type=int, required=True)
    schedule.add_argument("--home")


def _sync_confirm(args):
    if getattr(args, "yes", False):
        return _auto_confirm
    return _confirm_capture


def _sync_install(home, host, install_id="", args=None):
    from jiuwen_memory_entry.local.install import select_install

    return select_install(
        home,
        host,
        install_id=install_id or None,
        profile=(getattr(args, "profile", None) or None) if args else None,
        edition=(getattr(args, "edition", None) or None) if args else None,
        scope=(getattr(args, "scope", None) or None) if args else None,
        include_suspended=_local_revoke(args),
    )


def _local_revoke(args) -> bool:
    return (
        getattr(args, "sync_action", "") == "revoke" and getattr(args, "delete", "none") == "none"
    )


def _sync_egress(home, install) -> str:
    from jiuwen_memory_entry.local.install import _egress_rows, _egress_text

    discovery = live_discovery(home)
    if discovery is None:
        return "service is not running; start it before syncing"
    token = (home.installs_dir / install.install_id / "token").read_text(
        encoding="utf-8"
    ).strip()
    return _egress_text(_egress_rows(home, install, token, discovery))


def _run_sync(args) -> int:
    from jiuwen_memory_entry.local.install import set_sync_grant
    from jiuwen_memory_entry.local.scan import resolve_pending_sync
    from jiuwen_memory_entry.local.sync.grant import SyncGrant, change_grant, new_grant

    home = _home(args)
    install = _sync_install(
        home, args.host, getattr(args, "install", "") or "", args
    )
    if install is None:
        _err(f"no connected install for {args.host}")
        return 1
    grant = SyncGrant.from_dict(install.sync or {})
    if args.sync_action == "status":
        discovery = live_discovery(home)
        if discovery is not None:
            token = (home.installs_dir / install.install_id / "token").read_text(
                encoding="utf-8"
            ).strip()
            status, result = ServiceClient(discovery, token).post(
                "/local/sync/status", {}
            )
            if status == 200:
                _out(json.dumps(result, ensure_ascii=False))
                return 0
        _out(json.dumps(install.sync or {}, ensure_ascii=False))
        return 0
    if args.sync_action == "task":
        discovery = ensure_service(home)
        token = (home.installs_dir / install.install_id / "token").read_text(
            encoding="utf-8"
        ).strip()
        return _poll_sync_task(
            ServiceClient(discovery, token),
            args.task_id,
            args.host,
            install_id=install.install_id,
            home_root=home.root,
        )
    if args.sync_action == "schedule":
        if grant is None:
            _err("grant sync first")
            return 1
        set_sync_grant(home, install.install_id, change_grant(grant, interval=args.interval))
        return 0
    if args.sync_action == "grant":
        from jiuwen_memory_entry.local.hosts import CAPABILITIES

        types = {item.strip() for item in args.types.split(",") if item.strip()}
        if args.sessions:
            types.add("session_turn")
        if "trajectory" in types and "session_turn" not in types:
            _err("trajectory import requires --sessions")
            return 3
        if "session_turn" in types:
            capability = CAPABILITIES.get(args.host)
            if capability is not None and capability.session_import != "supported":
                _err(
                    f"{args.host} session import is {capability.session_import}; "
                    "grant without --sessions to import supported types"
                )
                return 3
        project = args.project or install.project
        try:
            candidate = new_grant(
                args.dir, types=types, target_space=project,
                mirror_deletes=args.mirror_deletes, interval=args.interval,
            )
        except ValueError as exc:
            _err(str(exc))
            return 1
        message = (
            _sync_egress(home, install)
            + "\nwill read: "
            + ", ".join(args.dir)
            + f"\ntypes: {', '.join(sorted(types))}"
            + f"\ntarget space: {project}"
            + "\nprofile entries contain personal information and become visible to "
            "the space's members"
        )
        if not _sync_confirm(args)(message):
            return 1
        set_sync_grant(home, install.install_id, candidate)
        resolve_pending_sync(home, install.install_id)
        _out(f"grant {candidate.grant_id} v{candidate.version}")
        return 0
    if grant is None:
        _err("sync is not granted; run `jiuwen-memory sync grant <host> --dir <dir>`")
        return 1
    if _local_revoke(args):
        set_sync_grant(
            home, install.install_id, change_grant(grant, revoked=True), expected=install,
        )
        _out("sync revoked")
        return 0
    if args.sync_action in {"revoke", "resolve", "recheck"}:
        discovery = ensure_service(home)
        token = (home.installs_dir / install.install_id / "token").read_text(
            encoding="utf-8"
        ).strip()
        client = ServiceClient(discovery, token)
        if args.sync_action == "revoke":
            status, result = client.post("/local/sync/revoke", {"delete": args.delete})
            if status != 200:
                _err(f"sync revoke cleanup failed: HTTP {status} {result.get('error', '')}")
                return 1
            _out(json.dumps(result, ensure_ascii=False))
            set_sync_grant(home, install.install_id, change_grant(grant, revoked=True))
            _out("sync revoked")
            return 0
        if args.sync_action == "resolve":
            status, result = client.post(
                "/local/sync/resolve",
                {
                    "op": args.op,
                    "action": args.action,
                    "replace_choice": getattr(args, "replace_choice", None),
                },
            )
            if status != 200:
                _err(f"sync resolve failed: HTTP {status} {result.get('error', '')}")
                return 1
            _out(json.dumps(result, ensure_ascii=False))
            return 0
        status, result = client.post("/local/sync/recover", {}, timeout=SYNC_REQUEST_TIMEOUT)
        if status != 200:
            _err(f"sync recheck failed: HTTP {status} {result.get('error', '')}")
            return 1
        _out(json.dumps(result, ensure_ascii=False))
        return 0
    if grant.revoked:
        _err("sync is revoked; grant again before running")
        return 1
    if getattr(args, "mirror_deletes", False) and not grant.mirror_deletes:
        _err("mirror deletes must be enabled by `sync grant --mirror-deletes`")
        return 3
    body = {
        "dry_run": bool(getattr(args, "dry_run", False)),
        "since": getattr(args, "since", None),
        "limit": getattr(args, "limit", None),
    }
    body = {key: value for key, value in body.items() if value is not None}
    discovery = ensure_service(home)
    token = (home.installs_dir / install.install_id / "token").read_text(
        encoding="utf-8"
    ).strip()
    client = ServiceClient(discovery, token)
    if not body.get("dry_run"):
        status, preview = client.post("/local/sync", {**body, "dry_run": True})
        if status != 200:
            _err(f"sync preview failed: HTTP {status} {preview.get('error', '')}")
            return 1
        _out(json.dumps(preview, ensure_ascii=False))
        if preview.get("failed"):
            # failed 说明本次增量没导全（如拆包/读取异常），不能当成成功让脚本继续。
            return 1
        if not getattr(args, "yes", False) and not _sync_confirm(args)("apply this sync?"):
            return 1
        if preview.get("plan_id"):
            body["plan_id"] = preview["plan_id"]
    if body.get("dry_run"):
        status, report = client.post("/local/sync", body)
        if status != 200:
            _err(f"sync preview failed: HTTP {status} {report.get('error', '')}")
            return 1
        _out(json.dumps(report, ensure_ascii=False))
        return 1 if report.get("failed") else 0

    task_id = uuid.uuid4().hex
    body["task_id"] = task_id
    _out(f"sync task: {args.host} {task_id}")
    status, task = client.post("/local/sync", body)
    if status != 202:
        _err(f"sync task could not be queued: HTTP {status} {task.get('error', '')}")
        return 1
    return _poll_sync_task(
        client,
        task_id,
        args.host,
        install_id=install.install_id,
        home_root=home.root,
        from_scan=getattr(args, "from_scan", False),
    )


def _poll_sync_task(
    client: ServiceClient,
    task_id: str,
    host: str,
    *,
    install_id: str,
    home_root: Path,
    from_scan: bool = False,
) -> int:
    terminal = {"completed", "partial", "failed", "interrupted"}
    last_progress = None
    while True:
        try:
            status, task = client.post("/local/sync/task", {"task_id": task_id})
        except ServiceUnavailable as exc:
            _err(
                f"could not poll sync task {task_id}: {exc}; resume with "
                f"`jiuwen-memory sync task {host} {task_id}`"
            )
            return 1
        if status != 200:
            _err(
                f"sync task {task_id} is not available: HTTP {status} "
                f"{task.get('error', '')}; retry with "
                f"`jiuwen-memory sync task {host} {task_id}`"
            )
            return 1
        state = str(task.get("state", ""))
        if state in terminal:
            _out(json.dumps(task, ensure_ascii=False))
            result = task.get("result") or {}
            if result.get("unconfirmed"):
                summary = "Some writes are still unconfirmed."
                if from_scan:
                    summary = (
                        f"{install_id} connected and sync authorized. "
                        f"{result.get('added', 0)} added, "
                        f"{result.get('updated', 0)} updated, "
                        f"{result.get('unconfirmed')} unconfirmed."
                    )
                target = f"{host} --install {install_id}"
                target += f' --home "{home_root}"'
                _err(
                    f"{summary} "
                    f"Run `jiuwen-memory sync status {target}` to inspect them "
                    f"or `jiuwen-memory sync recheck {target}` to check for receipts."
                )
                return 1
            return 0 if state == "completed" else 1
        progress = task.get("progress") or {}
        snapshot = (
            state,
            progress.get("completed"),
            progress.get("total"),
        )
        if snapshot != last_progress:
            suffix = ""
            if progress.get("total") is not None:
                suffix = f" {progress.get('completed', 0)}/{progress['total']} sources processed"
            _out(f"sync task {task_id}: {state}{suffix}")
            last_progress = snapshot
        time.sleep(1.0)


# -- scan -------------------------------------------------------------------- #

_SCAN_ACTIONS = frozenset({
    "run", "status", "include", "launcher", "auto-connect", "revoke",
})


def _scan_depth(text: str) -> int:
    """``--depth`` value: a positive number of directory levels."""
    try:
        depth = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("depth must be an integer") from exc
    if depth < 1:
        raise argparse.ArgumentTypeError("depth must be at least 1")
    return depth


def _scan_parser(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="scan_action", required=True)
    run = actions.add_parser("run", help="scan the allowed locations and connect what is found")
    run.add_argument("--home")
    run.add_argument(
        "--add-dir", action="append", default=[], metavar="DIR",
        help="project directory to scan as well (repeatable)",
    )
    run.add_argument(
        "--remove-dir", action="append", default=[], metavar="DIR",
        help="user-added directory to stop scanning (repeatable)",
    )
    run.add_argument(
        "--depth", type=_scan_depth, help="levels to descend in user-added directories"
    )
    run.add_argument("--dry-run", action="store_true", help="list only, connect nothing")
    run.add_argument("--yes", action="store_true", help="allow the scan without interaction")
    run.add_argument(
        "--background", action="store_true",
        help="unattended run: asks nothing and never grants the scan itself",
    )
    status = actions.add_parser("status", help="show the scan grant and what is waiting")
    status.add_argument("--home")
    include = actions.add_parser(
        "include", help="make an ignored instance eligible for auto-connect again"
    )
    include.add_argument("key", help="instance key as listed by `scan status`")
    include.add_argument("--home")
    launcher = actions.add_parser(
        "launcher", help="bind an explicit local launcher to one scanned instance"
    )
    launcher.add_argument("key", help="instance key as listed by `scan status`")
    launcher.add_argument("path", nargs="?", help="absolute local launcher path")
    launcher.add_argument("--clear", action="store_true", help="remove the override")
    launcher.add_argument("--home")
    auto = actions.add_parser(
        "auto-connect", help="turn automatic connecting of new instances on or off"
    )
    auto.add_argument("state", choices=("on", "off"))
    auto.add_argument("--home")
    revoke = actions.add_parser(
        "revoke", help="stop scanning and auto-connecting; installs and sync grants stay"
    )
    revoke.add_argument("--home")


def _scan_run_namespace(home: MemoryHome) -> argparse.Namespace:
    """Arguments of ``scan run`` with every option at its default."""
    return argparse.Namespace(
        command="init",
        scan_action="run",
        home=str(home.root),
        add_dir=[],
        remove_dir=[],
        depth=None,
        dry_run=False,
        yes=False,
        background=False,
    )


def _ask(text: str, prompt: str, *, default: bool) -> bool:
    """Show ``text``, then ask ``prompt``; without a terminal ``default`` answers."""
    if text:
        _out(text)
    if not sys.stdin.isatty():
        return default
    answer = input(f"{prompt} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    return default if not answer else answer in {"y", "yes"}


def _instance_label(instance: dict) -> str:
    """Readable form of a scanned instance."""
    fields = []
    for name in ("profile", "edition", "scope", "project_root"):
        value = instance.get(name)
        if value:
            fields.append(f"{name}={value}")
    return " ".join((*fields, f"config_root={instance.get('config_root', '')}"))


def _quote_powershell_arg(value: str) -> str:
    """PowerShell single-quoted literal: ``$``, spaces and pipes stay literal."""
    return "'" + value.replace("'", "''") + "'"


def _quote_shell_arg(value: str) -> str:
    """Quote one argument for the shell targeted by the restore hint.

    POSIX shells use shlex.quote. Windows hints explicitly target PowerShell,
    whose single-quoted strings keep ``$``, spaces, pipes and double quotes
    literal; an embedded single quote is doubled.
    """
    if os.name != "nt":
        return shlex.quote(value)
    return _quote_powershell_arg(value)


def _scan_include_command(home: MemoryHome, key: str) -> str:
    """The exact ``scan include`` command for this data directory and key."""
    return " ".join(
        (
            "jiuwen-memory",
            "scan",
            "include",
            _quote_shell_arg(key),
            "--home",
            _quote_shell_arg(str(home.root)),
        )
    )


def _scan_command_hint(command: str) -> str:
    """Label the target shell on Windows; POSIX hints use the default shell."""
    if os.name == "nt":
        return f"run in PowerShell: `{command}`"
    return f"use `{command}`"


def _scan_restore_hint(home: MemoryHome, key: str) -> str:
    return _scan_command_hint(_scan_include_command(home, key))


def _scan_action_text(connection, home: MemoryHome | None = None) -> str:
    """What the user can do about one probed instance's connection state."""
    target = home or resolve_home()
    if connection.state == "conflict":
        return f"resolve conflicting installations before connecting ({connection.reason})"
    if connection.state == "connected":
        return "none — already connected"
    if connection.state == "suspended":
        return "suspended by Swarm — use an explicit connection or retry authorized recovery"
    if connection.state in {"ignored", "disconnected"}:
        if not connection.can_include:
            return "manual confirmation required — multiple matching install records"
        return f"{_scan_restore_hint(target, connection.key)} to restore eligibility"
    if connection.state == "manual":
        return "manual intervention required"
    if connection.state == "eligible":
        return "connect"
    return "none — not connectable"


def _scan_candidate_text(result, connection=None, home: MemoryHome | None = None) -> str:
    from jiuwen_memory_entry.local.scan import instance_key

    lines = [
        f"{result.state}: {result.host} {_instance_label(result.instance)}",
        f"  key: {instance_key(result.host, result.instance)}",
        f"  evidence: {', '.join(result.evidence)}",
        f"  hooks: {'on' if HOSTS[result.host].default_hooks else 'off'} by default",
        f"  importable: {', '.join(result.importable) or 'none'}",
    ]
    if connection is not None:
        lines.append(f"  connection: {connection.state}")
        lines.append(f"  action: {_scan_action_text(connection, home)}")
        if connection.install_id:
            lines.append(f"  install: {connection.install_id}")
        if connection.install_status:
            lines.append(f"  install_status: {connection.install_status}")
        if connection.install_issue:
            lines.append(f"  install_issue: {connection.install_issue}")
    if result.reason:
        lines.append(f"  reason: {result.reason}")
    return "\n".join(lines)


def _scan_consent(extra_dirs: Sequence[str], depth: int) -> str:
    """What the scan will do, shown before the user allows it (nothing was looked at yet)."""
    from jiuwen_memory_entry.local.scan import default_locations

    lines = ["scan authorization: agents are looked for in"]
    lines.extend(f"  {path}" for path in default_locations())
    lines.extend(f"  {path} (user-added)" for path in extra_dirs)
    if extra_dirs:
        lines.append(f"user-added directories are descended at most {depth} levels")
    lines.append("in user directories only paths are checked, including names of files and folders")
    if sys.platform == "win32":
        lines.append("Windows also checks desktop install registrations and product manifests")
    elif sys.platform == "darwin":
        lines.append(
            "macOS also checks application metadata in /Applications and ~/Applications"
        )
    lines.append(
        "when the service runs, it automatically connects discovered agents "
        "and instances that appear later"
    )
    return "\n".join(lines)


def _scan_extra_dirs(grant, added: list[str], removed: list[str]) -> tuple[str, ...]:
    """The user-added directories after ``--add-dir`` and ``--remove-dir``."""
    kept = list(grant.extra_dirs)
    for item in removed:
        target = str(Path(item).expanduser().resolve())
        kept = [path for path in kept if path != target]
    return tuple(dict.fromkeys((*kept, *added)))


def _scan_notes(report) -> None:
    for note in report.truncated:
        _out(f"not fully scanned: {note}")
    for note in report.skipped:
        _out(f"skipped: {note}")


def _scan_run(home: MemoryHome, args) -> int:
    from jiuwen_memory_entry.local.scan import (
        apply_host_homes,
        capture_host_homes,
        change_scan_grant,
        classify_and_select,
        connect_results,
        load_scan_grant,
        probe_all,
        scan_grant_incompatible,
        update_scan_grant,
    )

    grant = load_scan_grant(home)
    changes: dict = {}
    if args.add_dir or args.remove_dir:
        changes["extra_dirs"] = _scan_extra_dirs(grant, args.add_dir, args.remove_dir)
    if args.depth is not None:
        changes["depth"] = args.depth
    if not grant.allowed:
        if args.background:
            if scan_grant_incompatible(home):
                _out(
                    "scan settings are incompatible; run "
                    '"jiuwen-memory scan --yes" to reauthorize'
                )
            else:
                _out("scan is not allowed: nothing was looked at")
            return 0
        if not args.yes:
            if not sys.stdin.isatty():
                _out(
                    "scan is not allowed: run \"jiuwen-memory scan\" in an interactive "
                    "terminal to allow it"
                )
                return 0
            consent = _scan_consent(
                changes.get("extra_dirs", grant.extra_dirs),
                changes.get("depth", grant.depth),
            )
            if not _ask(consent, "allow scanning?", default=True):
                _out("scan not allowed: nothing was looked at")
                return 0
        changes["allowed"] = True
    if not args.background and not args.dry_run:
        persisted = {**grant.host_homes, **capture_host_homes()}
        if persisted != grant.host_homes:
            changes["host_homes"] = persisted
    if changes:
        # 预览只借用内存里的临时授权扫这一次，不回写授权单：`--dry-run --add-dir` /
        # `--depth` 和首次预览的同意都只在本次生效（F17 D16「--dry-run 只列结果，
        # 不改写授权单」）。否则预览过的范围会被默认开启的 auto_connect 后台接入。
        if args.dry_run:
            grant = change_scan_grant(grant, **changes)
        else:
            def apply_latest(current):
                updates = {}
                if current.extra_dirs != grant.extra_dirs or current.depth != grant.depth:
                    raise ValidationError(
                        "scan settings changed while awaiting confirmation; run scan again"
                    )
                if args.add_dir or args.remove_dir:
                    updates["extra_dirs"] = _scan_extra_dirs(
                        current, args.add_dir, args.remove_dir
                    )
                if args.depth is not None:
                    updates["depth"] = args.depth
                if "allowed" in changes:
                    updates["allowed"] = True
                if "host_homes" in changes:
                    updates["host_homes"] = {
                        **current.host_homes, **capture_host_homes()
                    }
                return change_scan_grant(current, **updates)

            grant = update_scan_grant(
                home,
                apply_latest,
                replace_incompatible="allowed" in changes,
            )
    if args.background:
        apply_host_homes(grant)
    report = probe_all(grant)
    if args.background:
        from jiuwen_memory_entry.local._swarm import _check_connection, _WorkerStopped

        try:
            _check_connection(home)
        except _WorkerStopped:
            _out("scan cancelled: Swarm stopped")
            return 0
        except (OSError, ValueError) as exc:
            _err(f"scan cancelled: cannot verify Swarm Worker ({type(exc).__name__})")
            return 1
    can_save_snapshot = not args.background or grant.auto_connect
    if not args.dry_run and can_save_snapshot:
        from jiuwen_memory_entry.local.portal_catalog import save_snapshot, scan_snapshot

        save_snapshot(home, scan_snapshot(report))
    classification = classify_and_select(
        home, report, grant, persist=not args.dry_run, background=args.background,
    )
    connections = classification.connections
    found = classification.candidates
    total = len(report.results)
    _out(
        f"scan: {total} instance(s) detected, {len(found)} to connect, "
        f"{total - len(found)} only listed"
    )
    for result, connection in zip(report.results, connections, strict=True):
        _out(_scan_candidate_text(result, connection, home))
    if args.dry_run or (args.command == "init" and live_discovery(home) is None):
        _scan_notes(report)
        return 0
    chosen = found
    reconnecting = []
    if args.background:
        if not grant.auto_connect:
            _out("auto-connect is off: nothing was connected")
            _scan_notes(report)
            return 0
    else:
        chosen = []
        asked = sys.stdin.isatty()
        for result in found:
            label = f"{result.host} {_instance_label(result.instance)}"
            if not asked and not args.yes and not result.auto_connect_eligible:
                if grant.auto_connect:
                    _out(
                        f"skipped: {label} "
                        "(explicit confirmation is required; nothing was connected)"
                    )
                continue
            if _ask("", f"connect {label}?", default=grant.auto_connect):
                chosen.append(result)
                continue
            if asked:
                message = f"skipped: {label} (not connected this time"
                if grant.auto_connect:
                    message += "; automatic scans can connect it later"
                _out(message + ")")
        if asked:
            for result, connection in zip(report.results, connections, strict=True):
                if (
                    not connection.can_include
                    or connection.state not in {"ignored", "manual", "disconnected"}
                ):
                    continue
                label = f"{result.host} {_instance_label(result.instance)}"
                action = "reconnect" if connection.state == "disconnected" else "connect"
                if _ask("", f"{action} {label}?", default=False):
                    reconnecting.append(result)
        if not asked and not grant.auto_connect and found:
            _out("auto-connect is off: nothing was connected")
    replacement_confirm = (
        (lambda checked: _confirm_replacement(args, checked))
        if not args.background and not args.yes and sys.stdin.isatty()
        else None
    )
    replacement_options = {"check_replacements": True}
    if replacement_confirm is not None:
        replacement_options["replace_confirm"] = replacement_confirm
    allow_known_residual_reuse = replacement_confirm is not None
    outcomes = (
        connect_results(
            home, chosen, confirm=_auto_confirm, background=args.background,
            allow_known_residual_reuse=allow_known_residual_reuse,
            **replacement_options,
        )
        if chosen
        else []
    )
    outcomes += (
        connect_results(
            home,
            reconnecting,
            confirm=_auto_confirm,
            allow_excluded=True,
            allow_known_residual_reuse=allow_known_residual_reuse,
            **replacement_options,
        )
        if reconnecting
        else []
    )
    failed = False
    for outcome in outcomes:
        text = f"{outcome.state}: {outcome.host}"
        if outcome.install_id:
            text += f" install={outcome.install_id}"
        if outcome.message:
            text += f" ({outcome.message})"
        _out(text)
        failed = failed or (
            outcome.state in {"incomplete", "aborted", "partial"}
            or (not args.background and outcome.state == "needs_confirmation")
        )
    if not args.background:
        failed = not _scan_sync_prompts(home, [*chosen, *reconnecting], outcomes) or failed
    _scan_notes(report)
    return 1 if failed else 0


def _scan_sync_prompts(home: MemoryHome, chosen, outcomes) -> bool:
    """Offer, per freshly connected install, to authorize syncing the host's own memory.

    The scan never grants sync itself (F17 D16): the user decides per install,
    and the grant flow shows what would be read and where it goes. Sessions are
    left out by default, as in ``sync grant``.
    """
    from jiuwen_memory_entry.local.scan import (
        SCAN_RUNTIME_SAVE_FAILED,
        instance_key,
    )

    by_key = {instance_key(result.host, result.instance): result for result in chosen}
    granted = True
    for outcome in outcomes:
        if outcome.state != "complete" and not (
            outcome.state == "partial" and outcome.issue == SCAN_RUNTIME_SAVE_FAILED
        ):
            continue
        result = by_key.get(outcome.key)
        if result is None:
            continue
        types = [item for item in result.importable if item != "session_turn"]
        if not result.memory_roots or not types:
            continue
        question = f"authorize syncing {outcome.host}'s existing memory now?"
        if not _ask("", question, default=False):
            continue
        if (
            _run_sync(
                argparse.Namespace(
                    command="sync",
                    sync_action="grant",
                    host=outcome.host,
                    install=outcome.install_id,
                    home=str(home.root),
                    dir=list(result.memory_roots),
                    types=",".join(types),
                    sessions=False,
                    profile=None,
                    edition=None,
                    scope=None,
                    project=None,
                    mirror_deletes=False,
                    interval=0,
                    yes=False,
                )
            )
            != 0
        ):
            granted = False
            continue
        # F17 D16/D15：授权后先本地 dry-run 展示摘要，再请用户确认是否写入；
        # 拒绝只保留授权，稍后可用 `sync run` 手动执行。
        run_fields = {
            "command": "sync",
            "sync_action": "run",
            "host": outcome.host,
            "install": outcome.install_id,
            "home": str(home.root),
            "profile": None,
            "edition": None,
            "scope": None,
            "since": None,
            "limit": None,
            "mirror_deletes": False,
            "yes": True,
        }
        if _run_sync(argparse.Namespace(**run_fields, dry_run=True)) != 0:
            granted = False
            continue
        if not _ask("", f"write {outcome.host}'s memory now?", default=False):
            _out(
                f"{outcome.host} sync is authorized; run "
                f"`jiuwen-memory sync run --install {outcome.install_id}` later to write it"
            )
            continue
        if _run_sync(argparse.Namespace(**run_fields, dry_run=False, from_scan=True)) != 0:
            granted = False
    return granted


def _scan_status(home: MemoryHome, grant) -> None:
    from jiuwen_memory_entry.local.install import _load_install
    from jiuwen_memory_entry.local.scan import default_locations, scan_grant_incompatible

    _out(f"scan: {'allowed' if grant.allowed else 'not allowed'} (v{grant.version})")
    if not grant.allowed and scan_grant_incompatible(home):
        _out(
            "scan settings: incompatible format; run "
            '"jiuwen-memory scan --yes" to reauthorize'
        )
    _out("locations:")
    for path in default_locations():
        _out(f"  {path}")
    for path in grant.extra_dirs:
        _out(f"  {path} (user-added)")
    _out(f"depth: {grant.depth}")
    _out(f"auto-connect: {'on' if grant.auto_connect else 'off'}")
    _out("launcher overrides:")
    if not grant.launcher_overrides:
        _out("  none")
    for key, path in grant.launcher_overrides.items():
        _out(f"  {key} -> {path}")
    _out(f"dismissed: {', '.join(grant.dismissed) or 'none'}")
    _out(f"included again: {', '.join(grant.included) or 'none'}")
    _out(f"needs manual action: {', '.join(grant.manual) or 'none'}")
    _out("waiting for sync authorization:")
    if not grant.pending_sync:
        _out("  none")
    for install_id in grant.pending_sync:
        install = _load_install(home, install_id)
        state = f"{install.host}, {install.state}" if install is not None else "no install record"
        _out(f"  {install_id} ({state})")


def _run_scan(args) -> int:
    from jiuwen_memory_entry.local.scan import (
        ScanGrantReauthorizationRequired,
        change_scan_grant,
        include_instance,
        load_scan_grant,
        update_scan_grant,
    )

    home = _home(args)
    if not home.service_config.exists():
        return _not_initialized(home)
    if args.scan_action == "run":
        if __name__ == "__main__" and args.background:
            home = home.enter_background_directory(worker=True)
        return _scan_run(home, args)
    grant = load_scan_grant(home)
    if args.scan_action == "status":
        _scan_status(home, grant)
        return 0
    if args.scan_action == "include":
        if not include_instance(home, args.key):
            _err(f"not ignored: {args.key}")
            return 1
        _out(f"included: {args.key}")
        return 0
    if args.scan_action == "launcher":
        from jiuwen_memory_entry.local.hosts.discovery import validated_launcher
        from jiuwen_memory_entry.local.scan import instance_key, parse_instance_key

        if args.clear == bool(args.path):
            _err("provide exactly one launcher path, or use --clear")
            return 2
        host = args.key.split("|", 1)[0]
        if host not in HOSTS:
            _err(f"unknown host in instance key: {args.key}")
            return 2
        if args.clear:
            def clear(current):
                overrides = dict(current.launcher_overrides)
                overrides.pop(args.key, None)
                return change_scan_grant(current, launcher_overrides=overrides)

            update_scan_grant(home, clear)
            _out(f"launcher cleared: {args.key}")
            return 0
        parsed = parse_instance_key(args.key)
        if (
            parsed is None
            or parsed[0] != host
            or not Path(parsed[1]["config_root"]).is_absolute()
        ):
            _err(f"not a canonical instance key: {args.key}")
            return 2
        canonical = instance_key(host, parsed[1])
        if canonical != args.key:
            _err(f"not a canonical instance key: {args.key}")
            return 2
        launcher = validated_launcher(host, args.path)
        if launcher is None:
            _err(f"launcher is not a valid absolute {host} executable: {args.path}")
            return 2
        update_scan_grant(
            home,
            lambda current: change_scan_grant(
                current,
                launcher_overrides={
                    **current.launcher_overrides,
                    args.key: str(launcher),
                },
            ),
        )
        _out(f"launcher set: {args.key} -> {launcher}")
        return 0
    if args.scan_action == "auto-connect":
        update_scan_grant(
            home, lambda current: change_scan_grant(
                current, auto_connect=args.state == "on"
            )
        )
        _out(f"auto-connect: {args.state}")
        return 0
    if args.scan_action == "revoke":
        try:
            update_scan_grant(
                home,
                lambda current: change_scan_grant(current, allowed=False),
            )
        except ScanGrantReauthorizationRequired:
            _out("scan already revoked: incompatible settings were left unchanged")
            return 0
        _out(
            "scan revoked: no more scanning or auto-connecting; "
            "existing installs and sync grants are unchanged"
        )
        return 0
    return 2


def _pending_sync_hint(args) -> None:
    """Remind about installs connected by scan whose sync is not authorized yet.

    Best-effort: it runs before the command the user actually asked for, so a grant
    that cannot be read (or a lock another process holds) skips the hint instead of
    failing that command.
    """
    if args.command in {"hook", "scan"} or not sys.stdin.isatty():
        return
    from jiuwen_memory_entry.local.scan import load_scan_grant

    pending: tuple[str, ...] = ()
    with suppress(ConflictError, OSError):
        pending = load_scan_grant(_home(args)).pending_sync
    if pending:
        _err(
            f"{len(pending)} agent(s) connected by scan are waiting for sync authorization: "
            'run "jiuwen-memory scan status"'
        )


# -- hooks ------------------------------------------------------------------- #


def _hooks_parser(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    for name in ("enable", "disable", "status"):
        action = actions.add_parser(name)
        action.add_argument("host", choices=HOOK_HOSTS)
        action.add_argument("--install")
        action.add_argument("--profile")
        action.add_argument("--home")
        action.add_argument("--yes", action="store_true")


def _hooks_confirm(args):
    if args.yes:
        return _auto_confirm
    return _confirm_capture


def _run_hooks(args) -> int:
    from jiuwen_memory_entry.local.install import select_install, set_hooks

    home = _home(args)
    install = select_install(
        home,
        args.host,
        install_id=getattr(args, "install", None) or None,
        profile=getattr(args, "profile", None) or None,
    )
    if install is None:
        _err(f"no connected install for {args.host}")
        return 1
    if args.action == "status":
        _out("enabled" if install.hooks else "disabled")
        return 0
    result = set_hooks(
        home,
        install.install_id,
        args.action == "enable",
        confirm=_hooks_confirm(args) if args.action == "enable" else None,
    )
    _out(f"{result.state}: {result.message}")
    return 0 if result.state == "complete" else 1


# -- takeover ---------------------------------------------------------------- #


def _takeover_parser(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="takeover_action", required=True)
    on = actions.add_parser(
        "on", help="switch the host's own memory off: agent memory takes over"
    )
    off = actions.add_parser("off", help="switch the host's own memory back on")
    status = actions.add_parser("status", help="show which installs are taken over")
    for action in (on, off, status):
        action.add_argument("host", choices=HOST_NAMES)
        action.add_argument("--install")
        action.add_argument("--profile")
        action.add_argument("--home")
        action.add_argument("--yes", action="store_true")


def _takeover_confirm(args):
    if args.yes:
        return _auto_confirm
    return _confirm_capture


def _takeover_sync_ok(home: MemoryHome, install) -> bool:
    """Whether ``install`` may be taken over: a live sync grant and a finished sync.

    The service knows whether the last sync finished. Takeover waits until all
    three are empty/zero: ``unconfirmed`` operations, ``new_in_source`` items not
    yet mirrored, and ``pending_cleanups`` still to reconcile. A service that
    cannot be asked counts the same way: takeover waits instead of guessing.
    """
    from jiuwen_memory_entry.local.sync.grant import SyncGrant

    grant = SyncGrant.from_dict(install.sync or {})
    if grant is None or grant.revoked:
        return False
    discovery = live_discovery(home)
    if discovery is None:
        return False
    try:
        token = (home.installs_dir / install.install_id / "token").read_text(
            encoding="utf-8"
        ).strip()
        status, result = ServiceClient(discovery, token).post("/local/sync/status", {})
    except (OSError, ServiceUnavailable):
        status, result = 0, {}
    return (
        status == 200
        and not result.get("unconfirmed")
        and not result.get("new_in_source")
        and not result.get("pending_cleanups")
    )


def _takeover_status_text(home: MemoryHome, install) -> str:
    from jiuwen_memory_entry.local.install import takeover_blocker, takeover_current

    entry = install.takeover.get("entry") or {}
    lines = [
        f"takeover: {'on' if entry else 'off'}: {install.host} install={install.install_id}"
    ]
    if entry:
        lines.append(f"  setting: {entry.get('path', '')} {entry.get('section', '')}")
        lines.append(f"  original value: {entry.get('value')!r}")
        lines.append(f"  own memory setting now: {takeover_current(home, install)!r}")
        if not install.hooks:
            lines.append(
                "  hooks are off, so nothing records this host: turn its own memory "
                f"back on with `jiuwen-memory takeover off {install.host}`"
            )
    else:
        reason = takeover_blocker(install)
        if reason:
            lines.append(f"  not offered: {reason}")
    return "\n".join(lines)


def _takeover_status(home: MemoryHome, args) -> int:
    from jiuwen_memory_entry.local.install import STATE_CONNECTED, _load_install

    shown = False
    if home.installs_dir.is_dir():
        for record in sorted(home.installs_dir.glob("*/install.json")):
            install = _load_install(home, record.parent.name)
            if install is None:
                continue
            if install.host != args.host or install.state != STATE_CONNECTED:
                continue
            if args.install and install.install_id != args.install:
                continue
            if args.profile and install.profile != args.profile:
                continue
            shown = True
            _out(_takeover_status_text(home, install))
    if not shown:
        _err(f"no connected install for {args.host}")
        return 1
    return 0


def _run_takeover(args) -> int:
    from jiuwen_memory_entry.local.install import select_install, set_takeover

    home = _home(args)
    if not home.service_config.exists():
        return _not_initialized(home)
    if args.takeover_action == "status":
        return _takeover_status(home, args)
    install = select_install(
        home,
        args.host,
        install_id=args.install or None,
        profile=args.profile or None,
    )
    if install is None:
        _err(f"no connected install for {args.host}")
        return 1
    enabled = args.takeover_action == "on"
    result = set_takeover(
        home,
        install.install_id,
        enabled,
        confirm=_takeover_confirm(args) if enabled else None,
        sync_ok=lambda current: _takeover_sync_ok(home, current),
    )
    _out(f"{result.state}: install={result.install_id} {result.message}".strip())
    return {"complete": 0, "unsupported": 3}.get(result.state, 1)


# -- migrate ----------------------------------------------------------------- #


def _migrate_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("host", choices=("jiuwenswarm",))
    parser.add_argument("--config", required=True)
    parser.add_argument("--actor-from-host")
    parser.add_argument("--home")
    parser.add_argument("--yes", action="store_true")


def _run_migrate(args) -> int:
    from jiuwen_memory_entry.local.migrate import (
        MigrationError,
        apply_migration,
        plan_migration,
    )

    home = _home(args)
    if not home.service_config.exists():
        return _not_initialized(home)
    try:
        plan = plan_migration(Path(args.config), actor_export=args.actor_from_host)
        report = apply_migration(
            home, plan, confirm=_auto_confirm if args.yes else _confirm_capture
        )
    except MigrationError as exc:
        _err(f"migrate failed: {exc}")
        return 1
    _out(f"{report.state}: install={report.install_id} verified={','.join(report.verified)}")
    for loss in report.losses:
        _out(f"loss: {loss}")
    return 0 if report.state == "complete" else 1


def _space_parser(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    recover = actions.add_parser("recover-admin", help="grant one install space administration")
    recover.add_argument("--space", required=True)
    recover.add_argument("--as", dest="install_id", required=True)
    recover.add_argument("--home")
    recover.add_argument("--yes", action="store_true")


def _recover_confirm(args):
    """Space recovery has no capture choice; do not read connect-only attributes."""
    if args.yes:
        return _auto_confirm
    return _confirm_capture


def _run_space(args) -> int:
    from jiuwen_memory_entry.local.migrate import MigrationError, recover_admin

    if args.action != "recover-admin":
        return 2
    home = _home(args)
    try:
        result = recover_admin(
            home,
            args.space,
            args.install_id,
            confirm=_recover_confirm(args),
        )
    except (MigrationError, ValidationError) as exc:
        _err(f"space recover-admin failed: {exc}")
        return 1
    _out(f"{result['state']}: {result.get('space', '')} -> {result.get('install_id', '')}")
    return 0 if result["state"] == "complete" else 1


# -- parser ----------------------------------------------------------------- #


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="jiuwen-memory",
        description="Jiuwen Memory local service: one resident memory per data directory",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="create the data directory and service.yaml")
    _init_parser(init)
    portal = sub.add_parser("portal", help="print a one-time local management Portal URL")
    portal.add_argument("--home")
    service = sub.add_parser("service", help="start/stop/status/install the resident service")
    _service_parser(service)
    connect_parser = sub.add_parser(
        "connect", help="install a host against the local service"
    )
    _connect_parser(connect_parser)
    leave = sub.add_parser("disconnect", help="remove one host installation")
    _disconnect_parser(leave)
    cleanup = sub.add_parser("cleanup", help="remove verified old DSH installation records")
    _cleanup_parser(cleanup)
    hook = sub.add_parser("hook", help="host hook entry point (reads JSON on stdin)")
    _hook_parser(hook)
    migrate = sub.add_parser("migrate", help="switch a host from the old Runtime to this service")
    _migrate_parser(migrate)
    space = sub.add_parser("space", help="space administration recovery")
    _space_parser(space)
    op = sub.add_parser("op", help="inspect a frozen turn operation")
    _op_parser(op)
    hooks = sub.add_parser("hooks", help="enable/disable/status a host hook layer")
    _hooks_parser(hooks)
    sync = sub.add_parser("sync", help="import host-owned memory into agent memory")
    _sync_parser(sync)
    scan = sub.add_parser("scan", help="find installed local agents and connect them")
    _scan_parser(scan)
    takeover = sub.add_parser(
        "takeover", help="let agent memory replace a host's own memory, or give it back"
    )
    _takeover_parser(takeover)
    for name, builder in _BUILDERS.items():
        extra = sub.add_parser(name)
        builder(extra)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    raw = list(sys.argv[1:] if argv is None else argv)
    # ``sync <host>`` is the documented shorthand for ``sync run <host>``.
    if (
        len(raw) >= 2
        and raw[0] == "sync"
        and raw[1] not in {
            "run", "status", "task", "grant", "revoke", "recheck", "resolve", "schedule",
        }
    ):
        raw.insert(1, "run")
    scan_action = raw[1] if len(raw) > 1 else ""
    if raw and raw[0] == "scan":
        unknown = scan_action not in _SCAN_ACTIONS and scan_action not in {"-h", "--help"}
        if not scan_action or unknown:
            raw.insert(1, "run")
    args = parser.parse_args(raw)
    _pending_sync_hint(args)
    handlers = {
        "init": _run_init,
        "portal": _run_portal,
        "service": _run_service,
        "connect": _run_connect,
        "disconnect": _run_disconnect,
        "cleanup": _run_cleanup,
        "hook": _run_hook,
        "migrate": _run_migrate,
        "space": _run_space,
        "op": _run_op,
        "hooks": _run_hooks,
        "sync": _run_sync,
        "scan": _run_scan,
        "takeover": _run_takeover,
    }
    registered = _REGISTERED_HANDLERS.get(args.command)
    if registered is not None:
        return registered(args)
    handler = handlers.get(args.command)
    if handler is None:
        parser.error(f"unknown command: {args.command}")
    try:
        return handler(args)
    except KeyboardInterrupt:
        return 130
    except (ServiceUnavailable, ConflictError, ValidationError, OSError) as exc:
        _err(f"error: {exc}")
        return 1


_REGISTERED_HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {}


def register_handler(name: str, handler: Callable[[argparse.Namespace], int]) -> None:
    """Pair a subcommand with its handler (both registration helpers are idempotent)."""
    _REGISTERED_HANDLERS[name] = handler


if __name__ == "__main__":
    raise SystemExit(main())
