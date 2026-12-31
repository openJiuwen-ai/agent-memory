# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Local operator's Portal adapter and isolated scanner/installer worker."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from jiuwen_memory.api import ConflictError, PermissionDeniedError, Scope, ValidationError
from jiuwen_memory_entry.core.error_response import read_process_stderr
from jiuwen_memory_entry.local._swarm import _check_connection
from jiuwen_memory_entry.local._swarm_connections import (
    _restore_clients,
    _set_restore,
    _suspend_clients,
    restore_replacement_confirmation,
)
from jiuwen_memory_entry.local.discovery import _WORKER_CLIENT
from jiuwen_memory_entry.local.home import (
    DEFAULT_MODEL,
    MemoryHome,
    _write_private,
    default_document_root,
    init_home,
)
from jiuwen_memory_entry.local.hosts.discovery import validated_launcher
from jiuwen_memory_entry.local.hosts.registry import HOSTS
from jiuwen_memory_entry.local.hosts.skill import (
    SKILL_NAME,
    generated_skill_header_valid,
    install_skill_document,
    skill_directory,
    skill_install_status,
)
from jiuwen_memory_entry.local.http_agents import HttpAgentTarget
from jiuwen_memory_entry.local.install import (
    STATE_CONNECTED,
    Installation,
    ProjectSpaceDenied,
    _load_install,
    covered_instances,
    current_mcp_config_matches,
    disconnect,
    install_instance_ref,
    lock_instances,
    verify_connection,
)
from jiuwen_memory_entry.local.locks import private_directory
from jiuwen_memory_entry.local.portal_catalog import (
    client_cards,
    import_sources,
    probe_target,
    read_snapshot,
    save_snapshot,
    scan_snapshot,
    snapshot_order,
)
from jiuwen_memory_entry.local.scan import (
    GRANT_FILE,
    HOST_HOME_VARIABLES,
    INSTANCE_FIELDS,
    NATIVE_HOST_HOMES,
    SCAN_CHECK_EVERY,
    SCAN_FIRST_DELAY,
    SCAN_STATE_FAILED,
    ProbeResult,
    ScanGrant,
    ScanGrantReauthorizationRequired,
    ScanReport,
    _installs,
    _same_instance,
    apply_host_homes,
    candidates,
    capture_host_homes,
    change_scan_grant,
    connect_results,
    instance_key,
    last_scan_start,
    load_scan_grant,
    probe_all,
    record_scan_start,
    replacement_confirmation,
    replacement_needs_confirmation,
    save_scan_grant,
    scan_due,
    scan_grant_lock,
)

logger = logging.getLogger(__name__)
_WORKER_ACTIONS = {"scan", "sources", "enable", "connect", "verify", "disconnect"}
_ACTIONS = (
    (_WORKER_ACTIONS - {"sources"})
    | {"status", "disable", "retry_swarm", "set_restore", "set_launcher"}
)
_OWNER = "portal-operator"
_INSTALL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}")
# A single connection can include a service reload and MCP handshake.
_WORKER_TIMEOUT = 180
_AUTO_TIMEOUT = 900


@dataclass(frozen=True)
class OperatorBinding:
    """One resolved Operator identity, optionally bound to an installation."""

    install: Installation | None
    auth: object | None

    @property
    def task_scope(self) -> Scope | None:
        if self.install is None:
            return None
        return Scope(org=self.install.actor.org, space=self.install.project)


class OperatorHomesError(ValueError):
    pass


def public_status(availability: str = "unbound") -> dict:
    return dict(
        availability=availability,
        scanned=False,
        auto_connect=False,
        busy=False,
        clients=client_cards({}, []),
        issues=[],
    )


def portal_action(payload: dict) -> tuple[str, str, bool, str]:
    if not isinstance(payload, dict):
        raise ValidationError("expected an Agent connections request")
    action = payload.get("action", "status")
    if not isinstance(action, str) or action not in _ACTIONS:
        raise ValidationError("unknown Agent connections action")
    targeted = {"connect", "verify", "disconnect", "set_restore", "set_launcher"}
    keys = {"action", "target"} if action in targeted else {"action"}
    if action == "set_launcher":
        keys.add("path")
        path = payload.get("path")
        if not isinstance(path, str) or not 0 < len(path) <= 4096:
            raise ValidationError("an absolute local launcher path is required")
    if action == "retry_swarm":
        keys.update({"target", "replace", "replacement_token"})
    if action == "set_restore" or (action == "connect" and "swarm_restore" in payload):
        keys.add("swarm_restore")
        if not isinstance(payload.get("swarm_restore"), bool):
            raise ValidationError("swarm_restore must be a boolean")
    if action in {"connect", "enable"}:
        keys.add("initialize")
        if "initialize" in payload and not isinstance(payload["initialize"], bool):
            raise ValidationError("initialize must be a boolean")
    if action in {"connect", "retry_swarm"}:
        keys.update({"replace", "replacement_token"})
        if "replace" in payload and not isinstance(payload["replace"], bool):
            raise ValidationError("replace must be a boolean")
    if payload.keys() - keys:
        raise ValidationError("unexpected Agent connections fields")
    target = payload.get("target", "")
    target_required = action in targeted or "target" in payload
    if target_required and (not isinstance(target, str) or not 0 < len(target) <= 256):
        raise ValidationError("a client card target is required")
    replacement_requested = payload.get("replace", False)
    token = payload.get("replacement_token", "")
    if replacement_requested:
        if not isinstance(token, str) or len(token) != 64:
            raise ValidationError(
                "replacement_token is required to replace an existing configuration"
            )
        if any(char not in "0123456789abcdef" for char in token):
            raise ValidationError(
                "replacement_token is required to replace an existing configuration"
            )
    if token and not replacement_requested:
        raise ValidationError("replacement_token requires replace")
    if action == "retry_swarm" and replacement_requested and not target:
        raise ValidationError("a restore target is required to replace existing configuration")
    if action == "retry_swarm" and target and not replacement_requested:
        raise ValidationError("replace is required for a targeted restore")
    return action, target, replacement_requested, token


def operator_url(
    home: MemoryHome, *, target_install_id: str = "", agent: str = "", tab: str = "agents",
    hide_team_memory: bool = False,
    experience_space: str | None = None,
) -> str:
    """Open a browser session for the local OS user, including before the first install."""
    if tab not in {"overview", "agents"}:
        raise ValidationError("invalid Portal tab")
    from jiuwen_memory.api import LocalTokenStore, Role, issue_token, token_digest
    from jiuwen_memory_entry.local.client import ServiceClient
    from jiuwen_memory_entry.local.discovery import ensure_service
    from jiuwen_memory_entry.local.install import _settings, _token_db

    service = ensure_service(home)
    with scan_grant_lock(home):
        settings = _settings(home)
        install = None
        if target_install_id:
            if not _INSTALL_ID.fullmatch(target_install_id):
                raise ValidationError("invalid target installation ID")
            install = _load_install(home, target_install_id)
            if install is None or install.state != STATE_CONNECTED:
                raise ValidationError("connected target installation required")
        owner_id = f"{_OWNER}:{target_install_id}" if install else _OWNER
        root = private_directory(home.run_dir / "portal-operator")
        directory = private_directory(root / target_install_id) if install else root
        path = directory / "token"
        if path.exists():
            token = path.read_text(encoding="utf-8").strip()
        else:
            token = issue_token()
            _write_private(path, token)
        org = (settings.get("local") or {}).get("org", "local")
        store = LocalTokenStore(_token_db(home, settings))
        try:
            store.register(owner_id, token_digest(token), Scope(org=org, user=_OWNER), Role.USER)
        finally:
            store.close()
        _write_private(root / "host-homes.json", json.dumps(capture_host_homes()))
    client = ServiceClient(service, token)
    launch = {"experience_space": experience_space} if experience_space is not None else {}
    if install:
        launch["write_target"] = {
            "space": install.project,
            "agent": install.actor.agent or agent,
            "session": "",
        }
    if launch:
        status, body = client.post(
            "/portal/api/launch",
            launch,
        )
        if status != 200 or not isinstance(body.get("portal_url"), str):
            raise PermissionDeniedError(message="could not open target Portal")
        url = urlsplit(body["portal_url"])
    else:
        url = urlsplit(client.portal_url())
    query = f"tab={tab}"
    if hide_team_memory:
        query += "&hide_team_memory=1"
    return urlunsplit(url._replace(query=query))


def is_operator(security, token_db: str) -> bool:
    from jiuwen_memory.api import LocalTokenStore

    if security.auth.auth_method != "local_token" or security.auth.actor.user != _OWNER:
        return False
    store = LocalTokenStore(token_db)
    try:
        owner = store.install_for_digest(security.auth.credential_id) or ""
        return owner == _OWNER or owner.startswith(f"{_OWNER}:")
    finally:
        store.close()


def operator_binding(home, security, token_db, write_scope=None) -> OperatorBinding | None:
    """Resolve an Operator identity and validate its optional installation target."""
    from jiuwen_memory.api import LocalTokenStore

    if security.auth.auth_method != "local_token" or security.auth.actor.user != _OWNER:
        return None
    store = LocalTokenStore(token_db)
    try:
        owner = store.install_for_digest(security.auth.credential_id) or ""
        if owner == _OWNER:
            return OperatorBinding(install=None, auth=None)
        if not owner.startswith(f"{_OWNER}:"):
            return None
        install_id = owner[len(_OWNER) + 1:]
        binding = _verified_install_binding(home, store, install_id)
        install = binding.install
    finally:
        store.close()
    if write_scope is not None and (
        write_scope.org != install.actor.org or write_scope.space != install.project
    ):
        raise PermissionDeniedError(message="target installation scope is invalid")
    return binding


def _verified_install_binding(home, store, install_id: str) -> OperatorBinding:
    if not _INSTALL_ID.fullmatch(install_id):
        raise PermissionDeniedError(message="invalid operator install id")
    install = _load_install(home, install_id)
    if install is None or install.state != STATE_CONNECTED:
        raise PermissionDeniedError(message="target installation is disconnected")
    try:
        token = (home.installs_dir / install_id / "token").read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise PermissionDeniedError(
            message="target installation credential is unavailable"
        ) from exc
    auth = store.resolve(token)
    if (
        auth is None
        or auth.actor != install.actor
        or store.install_for_digest(auth.credential_id) != install_id
    ):
        raise PermissionDeniedError(message="target installation credential is invalid")
    return OperatorBinding(install=install, auth=auth)


def operator_destination(
    home, security, token_db, write_scope, *, binding: OperatorBinding | None = None,
):
    """Use the bound installation's own principal for its Portal memory view."""
    from jiuwen_memory.api import new_request_context

    if binding is None:
        binding = operator_binding(home, security, token_db, write_scope)
    if binding is None or binding.install is None:
        return None
    install, auth = binding.install, binding.auth
    scope = replace(
        install.actor,
        space=install.project,
        agent=(write_scope.agent if write_scope is not None else "") or install.actor.agent,
        session=write_scope.session if write_scope is not None else "",
    )
    context = new_request_context(
        auth,
        surface=security.surface,
        peer=security.peer,
        request_id=security.request_id,
        attributes=security.attributes,
    )
    return context, scope


def _set_auto_connect(home, enabled, env):
    with scan_grant_lock(home):
        grant = load_scan_grant(home)
        changes = {"auto_connect": enabled}
        if enabled:
            homes = capture_host_homes(env)
            changes.update(allowed=True, host_homes={**grant.host_homes, **homes})
            record_scan_start(home)
        try:
            save_scan_grant(
                home,
                change_scan_grant(grant, **changes),
                replace_incompatible=enabled,
            )
        except ScanGrantReauthorizationRequired:
            if enabled:
                raise


def _manage_install(home, action, target, http=None):
    # Find the ID in the private registry before using it in a filesystem path.
    for install in _installs(home):
        if install.install_id != target:
            continue
        if install.state != STATE_CONNECTED or install.swarm_pending:
            continue
        spec = HOSTS.get(install.host)
        if spec is None or spec.probe is None:
            continue
        covered = covered_instances(install)
        with lock_instances(home, covered):
            fresh = _load_install(home, target)
            if not fresh or fresh.state != STATE_CONNECTED or fresh.swarm_pending:
                break
            if covered_instances(fresh) != covered:
                break
            if action == "verify":
                grant = load_scan_grant(home)
                report = probe_all(replace(grant, allowed=True))
                snapshot = scan_snapshot(report)
                if not any(
                    result.state == "found" and _same_instance(fresh, result)
                    for result in report.results
                ):
                    return {"snapshot": snapshot, "issues": [f"host_not_found:{fresh.install_id}"]}
                issue = verify_connection(home, fresh, http_url=http.url if http else "")
                if issue and issue != "target_changed":
                    issue = f"connect_failed:{fresh.host}:{issue}"
                return {"snapshot": snapshot, "issues": [issue] if issue else []}
            if not install_instance_ref(fresh).config_root or len(covered) != 1:
                return {"issues": ["target_changed"]}
            try:
                kept = http.disconnect(home, target) if http else disconnect(home, target)
            except ConflictError:
                return {"issues": ["agent_import_busy"]}
            if any(entry.cleanup_status == "incomplete" for entry in kept):
                return {"issues": ["cleanup_incomplete"]}
            return {"issues": ["kept_changes"] if kept else []}
    return {"issues": ["target_changed"]}


def _pending_replacement_state(home, snapshot, grant, http=None):
    if not grant.allowed or not grant.auto_connect or not snapshot:
        return None, []
    from jiuwen_memory_entry.local.install import (
        HostConfigConflict,
        InstanceRef,
        replacement_check,
    )

    results = []
    for matcher in snapshot.get("instances", []):
        if not isinstance(matcher, dict):
            continue
        host = matcher.get("host")
        instance = matcher.get("instance")
        if not isinstance(host, str) or not isinstance(instance, dict):
            continue
        results.append(
            ProbeResult(
                host,
                dict(instance),
                (),
                (),
                (),
                str(matcher.get("state", "found")),
                blocker=str(matcher.get("blocker") or ""),
                auto_connect_eligible=matcher.get("auto_connect_eligible") is True,
            )
        )
    report = ScanReport(results, [], [])
    from jiuwen_memory_entry.local.hosts import scoped_host_homes

    issues = []
    with scoped_host_homes(grant.host_homes):
        for result in candidates(
            home, report, grant, persist=False, background=True,
        ):
            try:
                checked = replacement_check(
                    home,
                    result.host,
                    InstanceRef(result.host, **result.instance),
                    http_url=getattr(http, "url", ""),
                )
            except HostConfigConflict as exc:
                issues.append(f"connect_failed:{result.host}:{exc.code}")
                continue
            except ValidationError:
                continue
            except (OSError, ValueError):
                issues.append(f"connect_failed:{result.host}")
                continue
            if not replacement_needs_confirmation(
                checked, allow_known_residual_reuse=False,
            ):
                continue
            return replacement_confirmation(
                result.host, result.instance, checked,
            ), issues
    return None, issues


def _manual_retry_confirmation(home, failed):
    if not failed:
        return None
    for client in _installs(home):
        if client.install_id not in failed:
            continue
        confirmation = restore_replacement_confirmation(home, client, manual_retry=True)
        if confirmation:
            return confirmation
    return None


def _pending_restore_state(home, installs):
    for install in installs:
        confirmation = restore_replacement_confirmation(home, install)
        if confirmation is not None:
            return confirmation
    return None


def run_action(
    home: MemoryHome,
    action: str,
    target: str,
    http: HttpAgentTarget | None = None,
    *,
    replace_confirmed: bool = False,
    replacement_token: str = "",
    swarm_restore: bool = False,
) -> dict:
    """Only the worker mutates host configuration or applies saved host environment variables."""
    grant = load_scan_grant(home)
    apply_host_homes(grant)
    if action == "sources":
        try:
            operator_homes = json.loads(
                (home.run_dir / "portal-operator" / "host-homes.json").read_text(
                    encoding="utf-8"
                )
            )
        except (OSError, ValueError):
            return {"roots": [], "types": []}
        if not isinstance(operator_homes, dict):
            return {"roots": [], "types": []}
        for name in NATIVE_HOST_HOMES.values():
            os.environ.pop(name, None)
        for name in HOST_HOME_VARIABLES:
            os.environ.pop(name, None)
            value = operator_homes.get(name)
            if isinstance(value, str) and Path(value).is_absolute():
                os.environ[name] = value
        report = probe_all(replace(grant, allowed=True))
        source = import_sources(target, report, max_entries=grant.max_entries)
        if source is None and report.incomplete:
            return {"error": "incomplete_scan"}
        return asdict(source) if source is not None else {}
    if action in {"disconnect", "verify"}:
        return _manage_install(home, action, target, http)
    if action == "enable":
        # The request enabled the policy before the worker was launched. A subsequent
        # disable or CLI revoke wins even if this process started late.
        if not grant.allowed or not grant.auto_connect:
            return {"issues": []}
        if http is None:
            from jiuwen_memory_entry.local.discovery import ensure_service

            ensure_service(home)
    report = probe_all(replace(grant, allowed=True))
    snapshot = scan_snapshot(report)
    if action == "scan":
        if not report.incomplete:
            try:
                save_snapshot(home, snapshot, refresh_only=True)
            except (OSError, ConflictError):
                logger.warning("Could not refresh Agent discovery snapshot", exc_info=True)
                return {"snapshot": snapshot, "issues": ["worker_failed"]}
        return {"snapshot": snapshot, "issues": []}
    if action == "enable":
        save_snapshot(home, snapshot)
        chosen = candidates(home, report, grant, background=True)
    else:
        chosen = [r for r in report.results if probe_target(r.host, r.instance) == target]
        if len(chosen) != 1:
            return {"snapshot": snapshot, "issues": ["target_changed"]}
        if chosen[0].state != "found":
            blocker = chosen[0].blocker or "client_not_installed"
            issue = f"host_not_ready:{chosen[0].host}:{blocker}"
            return {"snapshot": snapshot, "issues": [issue]}
    if http is not None and chosen:
        http.prepare_home(home)
    outcomes = connect_results(
        home,
        chosen,
        confirm=lambda _: True,
        background=action == "enable",
        allow_known_residual_reuse=action == "connect",
        selected=action == "connect",
        http=http,
        check_replacements=action in {"connect", "enable"},
        replace_confirmed=replace_confirmed,
        replacement_token=replacement_token,
    )
    issues = []
    confirmation = None
    selected_restore = swarm_restore and action == "connect" and http is None
    for outcome in outcomes:
        if outcome.state == "needs_confirmation":
            issues.append("replacement_required")
            confirmation = {
                "host": outcome.host,
                "target": target,
                **(outcome.confirmation or {}),
            }
            continue
        if selected_restore and outcome.state in {"complete", "partial"}:
            try:
                if _check_connection(home):
                    _set_restore(home, outcome.install_id, True)
                else:
                    issues.append("restore_not_saved")
            except (ConflictError, ValidationError, OSError, ValueError, RuntimeError):
                issues.append("restore_not_saved")
        if outcome.state == "partial":
            reason = outcome.issue or SCAN_STATE_FAILED
            issues.append(f"{SCAN_STATE_FAILED}:{outcome.host}:{reason}")
        if outcome.state == "conflict":
            issues.append(f"connect_failed:{outcome.host}:host_config_conflict")
            continue
        if outcome.state not in {"incomplete", "aborted", "unavailable"}:
            continue
        if outcome.issue == "target_changed":
            issues.append("target_changed")
            continue
        issue = f"connect_failed:{outcome.host}"
        if outcome.issue:
            issue += f":{outcome.issue}"
        issues.append(issue)
    result = {"snapshot": snapshot, "issues": issues}
    if confirmation is not None:
        result["confirmation"] = confirmation
    return result


class PortalAgentConnections:
    def __init__(
        self, home: MemoryHome, authorize, *,
        operator_homes=False, http: HttpAgentTarget | None = None,
        stopping=None, worker_generation=None, activity=None, child_runner=None,
        operator_token_db=None,
    ):
        self.home = home
        self.authorize = authorize
        self.operator_homes = operator_homes
        self._operator_token_db = operator_token_db
        self.http = http
        self._stopping = stopping
        self._worker_generation = worker_generation
        self._activity = activity
        self._child_runner = child_runner
        self._restored: dict[str, int] = {}
        self._lock = threading.Lock()
        self._policy_lock = threading.Lock()
        self._busy = False
        self._snapshot: dict = {}
        self._issues: list[str] = []
        self._confirmation: dict | None = None
        self._scan_stop = threading.Event()
        self._scan_thread: threading.Thread | None = None

    @property
    def busy(self):
        with self._lock:
            return self._busy

    def start_scan_schedule(self) -> bool:
        """Local owns its scan loop and only resumes approved clients here."""
        if self._generation():
            return self._restore_swarm_clients()

        def run():
            delay = SCAN_FIRST_DELAY
            while not self._scan_stop.wait(delay):
                delay = SCAN_CHECK_EVERY
                try:
                    self.scan_tick(time.time())
                except (OSError, ValidationError) as error:
                    logger.warning("HTTP Portal periodic Agent scan could not start (%s)",
                                   type(error).__name__)

        self._scan_thread = threading.Thread(target=run, name="http-agent-scan", daemon=True)
        self._scan_thread.start()
        return True

    def stop_scan_schedule(self) -> None:
        """Stop issuing periodic scans when the HTTP server closes."""
        self._scan_stop.set()
        if self._scan_thread is not None:
            self._scan_thread.join(timeout=5)

    def scan_tick(self, now: float) -> bool:
        """Start a due scan through the same worker as a browser operation."""
        with self._policy_lock:
            if self._scan_stop.is_set():
                return False
            grant = load_scan_grant(self.home)
            if not grant.allowed or not grant.auto_connect:
                return False
            if self.busy or not scan_due(last_scan_start(self.home), now):
                return False
            try:
                self._start("enable", "", False, scheduled_at=now)
            except ConflictError:
                # A manual action acquired the slot after the check.
                return False
            return True

    def _env(self):
        env = self.home.worker_env()
        generation = self._generation()
        if generation:
            env[_WORKER_CLIENT] = _check_connection(self.home, generation)
        if self.operator_homes:
            try:
                homes = json.loads(
                    (self.home.run_dir / "portal-operator" / "host-homes.json").read_text(
                        encoding="utf-8"
                    )
                )
            except (OSError, ValueError) as exc:
                raise OperatorHomesError from exc
            if not isinstance(homes, dict) or not all(
                isinstance(homes[name], str) and Path(homes[name]).is_absolute()
                for name in HOST_HOME_VARIABLES
                if name in homes
            ):
                raise OperatorHomesError
            for name in NATIVE_HOST_HOMES.values():
                env.pop(name, None)
            for name in HOST_HOME_VARIABLES:
                env.pop(name, None)
                if homes.get(name):
                    env[name] = homes[name]
        return env

    def _work(self, action, target, env, replace_confirmed, replacement_token, swarm_restore=False):
        result = {"issues": ["worker_failed"]}
        transport = [] if self.http is None else [
            str(self.http.port), json.dumps(asdict(self.http.owner)), self.http.host,
        ]
        if swarm_restore:
            transport = ["--swarm-restore"]
        try:
            # A file avoids waiting on a hung child's inherited output pipe after timeout.
            with (
                tempfile.TemporaryFile() as output_file,
                tempfile.TemporaryFile() as errors,
            ):
                try:
                    run = self._child_runner or subprocess.run
                    run(
                        [
                            sys.executable, "-m", "jiuwen_memory_entry.local.portal_agents",
                            str(self.home.root), action, target,
                            *(["--replace-confirmed"] if replace_confirmed else []),
                            *(
                                ["--replacement-token", replacement_token]
                                if replacement_token else []
                            ),
                            *transport,
                        ],
                        stdin=subprocess.DEVNULL, stdout=output_file, stderr=errors, env=env,
                        check=True,
                        timeout=_AUTO_TIMEOUT if action == "enable" else _WORKER_TIMEOUT,
                        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    )
                    output_file.seek(0)
                    output = json.load(output_file)
                    if (not isinstance(output, dict) or not isinstance(output.get("issues"), list)
                            or not isinstance(output.get("snapshot", {}), dict)):
                        raise ValueError("invalid Agent worker response")
                except (subprocess.CalledProcessError, ValueError) as exc:
                    reason = (
                        f"exit {exc.returncode}" if isinstance(exc, subprocess.CalledProcessError)
                        else type(exc).__name__
                    )
                    logger.warning(
                        "Portal Agent %s failed (%s), stderr=%s",
                        action, reason, read_process_stderr(errors) or "no safe error details",
                    )
                    return
                if output["issues"]:
                    # A handled MCP failure returns a normal worker exit with an issue code.
                    detail = read_process_stderr(errors)
                    if detail:
                        logger.warning("Portal Agent %s reported issues, stderr=%s", action, detail)
                result = output
        except subprocess.TimeoutExpired:
            result = {"issues": ["worker_timeout"]}
            logger.warning("Portal Agent worker timed out during %s", action)
        except OSError as exc:
            logger.warning("Portal Agent worker failed during %s (%s)", action, type(exc).__name__)
        finally:
            with self._lock:
                if "snapshot" in result:
                    self._snapshot = result["snapshot"]
                issues = result["issues"]
                confirmation = result.get("confirmation")
                if action != "connect":
                    issues = [issue for issue in issues if issue != "replacement_required"]
                    confirmation = None
                self._issues = issues
                self._confirmation = confirmation
                self._busy = False

    def request(self, payload, security):
        action, target, replace_confirmed, replacement_token = portal_action(payload)
        if not self.authorize(security, "read" if action == "status" else "write"):
            if action == "status":
                return public_status()
            raise PermissionDeniedError(message="local operator access required")
        if action == "status":
            return self._status()
        if action == "set_launcher":
            self._start(
                "scan",
                "",
                False,
                before_start=lambda: self._set_launcher(target, payload["path"]),
            )
            return self._status()
        if action == "retry_swarm" or "swarm_restore" in payload:
            generation = self._generation()
            if not generation:
                raise ValidationError("requires a Swarm-managed Local service")
            _check_connection(self.home, generation)
            if action == "retry_swarm":
                self._restore_swarm_clients(
                    retry=True, target=target, replacement_token=replacement_token,
                )
                return self._status()
            if action == "set_restore":
                if self.busy or self._stopping.is_set():
                    raise ConflictError(message="another Agent operation is running")
                _set_restore(self.home, target, payload["swarm_restore"])
                return self._status()
        if self.http and payload.get("initialize"):
            raise ValidationError("this HTTP instance is already running")
        # Keep policy changes ordered while allowing status polling during local I/O.
        with self._policy_lock if action in {"enable", "disable"} else nullcontext():
            if action == "disable":
                if self.home.service_config.is_file() or (
                    self.http and load_scan_grant(self.home).allowed
                ):
                    _set_auto_connect(self.home, False, {})
            else:
                self._start(
                    action, target, payload.get("initialize", False),
                    replace_confirmed=replace_confirmed,
                    replacement_token=replacement_token,
                    swarm_restore=payload.get("swarm_restore", False),
                )
        return self._status()

    def _set_launcher(self, target: str, path: str) -> Callable[[], None]:
        snapshot = self._snapshot
        matches = []
        for item in snapshot.get("instances", []):
            if not isinstance(item, dict) or item.get("host") not in HOSTS:
                continue
            instance = item.get("instance")
            if not isinstance(instance, dict):
                continue
            normalized = {name: instance.get(name, "") for name in INSTANCE_FIELDS}
            if not all(isinstance(value, str) for value in normalized.values()):
                continue
            if probe_target(item["host"], normalized) == target:
                matches.append((item["host"], normalized))
        if len(matches) != 1:
            raise ValidationError("client selection changed; refresh the list")
        host, instance = matches[0]
        launcher = validated_launcher(host, path)
        if launcher is None:
            raise ValidationError(
                f"launcher is not a valid absolute {host} executable"
            )
        key = instance_key(host, instance)
        grant_path = self.home.root / GRANT_FILE

        def restore(previous: str | None, expected: ScanGrant | None = None) -> None:
            with scan_grant_lock(self.home):
                if expected is not None and load_scan_grant(self.home) != expected:
                    return
                if previous is None:
                    grant_path.unlink(missing_ok=True)
                else:
                    _write_private(grant_path, previous)

        with scan_grant_lock(self.home):
            current = load_scan_grant(self.home)
            previous = grant_path.read_text(encoding="utf-8") if grant_path.is_file() else None
            updated = change_scan_grant(
                current,
                launcher_overrides={
                    **current.launcher_overrides,
                    key: str(launcher),
                },
            )
            try:
                save_scan_grant(self.home, updated)
            except Exception:  # noqa: BLE001 - restore across every failed atomic write
                restore(previous)
                raise
        return lambda: restore(previous, updated)

    def _generation(self) -> str:
        """Read this service's binding. Only mutations need the live Worker fence."""
        if self.http is not None or self._stopping is None or self._worker_generation is None:
            return ""
        return self._worker_generation()

    def _restore_swarm_clients(
        self, *, retry=False, target="", replacement_token="",
    ):
        """Serialize recovery with explicit Portal actions. Never grant consent on scan."""
        activity = self._activity

        def finish():
            with (activity.lock if activity else nullcontext()), self._lock:
                self._busy = False
                if activity:
                    activity.restoring = False

        def restore():
            try:
                failed = []
                if retry and not target:
                    failed = _suspend_clients(self.home, retry_only=True)
                if target:
                    restored = _restore_clients(
                        self.home,
                        self._stopping,
                        target=target,
                        replacement_token=replacement_token,
                    )
                    if target not in restored:
                        failed = [target]
                else:
                    restored = _restore_clients(self.home, self._stopping)
                confirmation = _manual_retry_confirmation(self.home, failed)
                if confirmation and confirmation["replacement_token"] == replacement_token:
                    confirmation = None
                with self._lock:
                    self._restored.update(restored)
                    self._confirmation = confirmation
                    if confirmation:
                        self._issues = ["replacement_required"]
                    elif target and target not in restored:
                        self._issues = ["restore_failed"]
            except Exception as exc:  # noqa: BLE001 - isolate background failures
                logger.warning("Swarm recovery incomplete (%s)", type(exc).__name__)
                with self._lock:
                    if isinstance(exc, ProjectSpaceDenied):
                        self._issues = ["restore_project_denied"]
                    elif isinstance(exc, OSError):
                        self._issues = ["restore_io_failed"]
                    else:
                        self._issues = ["restore_failed"]
            finally:
                finish()

        with (activity.lock if activity else nullcontext()), self._lock:
            unavailable = self._busy or not self._generation() or self._stopping.is_set()
            if unavailable or (activity and activity.reload_pending):
                if retry:
                    raise ConflictError(message="cannot retry Agent recovery now")
                return False
            if activity:
                activity.restoring = True
            self._busy = True
            self._issues = []
            self._confirmation = None
        try:
            threading.Thread(target=restore, name="swarm-restore", daemon=True).start()
        except RuntimeError:
            finish()
            with self._lock:
                self._issues = ["worker_failed"]
            return False
        return True

    def _start(
        self,
        action,
        target,
        initialize,
        *,
        scheduled_at=None,
        replace_confirmed=False,
        replacement_token="",
        swarm_restore=False,
        before_start: Callable[[], Callable[[], None]] | None = None,
    ):
        with self._lock:
            if self._busy or (self._stopping is not None and self._stopping.is_set()):
                raise ConflictError(message="another Agent connection operation is running")
            self._busy = True
        started = False
        rollback = None
        try:
            current = self._status()
            if target:
                if action == "verify":
                    targets = [c.get("verify_target") for c in current["clients"]]
                elif action == "disconnect":
                    targets = [c["target"] for c in current["clients"] if c.get("verify_target")]
                else:
                    connectable = {"available", "disconnected", "failed", "not_connected"}
                    targets = []
                    for client in current["clients"]:
                        if client.get("connect_target"):
                            targets.append(client["connect_target"])
                        elif client["status"] in connectable and client.get("target"):
                            targets.append(client["target"])
                        elif (
                            action == "connect"
                            and client["status"] == "not_ready"
                            and client.get("instance_target")
                        ):
                            targets.append(client["instance_target"])
                if target not in targets:
                    raise ConflictError(message="client selection changed; refresh the list")
            env = self._env()
            if initialize:
                init_home(self.home, document_root=default_document_root(), model=DEFAULT_MODEL)
            elif action != "scan" and current["availability"] == "uninitialized":
                raise ConflictError(message="confirm local service setup before connecting")
            if scheduled_at is not None:
                record_scan_start(self.home, scheduled_at)
            elif action == "enable":
                if self.http is not None:
                    self.http.prepare_home(self.home)
                _set_auto_connect(self.home, True, env)
            if before_start is not None:
                rollback = before_start()
            with self._lock:
                self._issues = []
                self._confirmation = None
            worker = threading.Thread(
                target=self._work,
                args=(
                    action,
                    target,
                    env,
                    replace_confirmed,
                    replacement_token,
                ),
                kwargs={"swarm_restore": True} if swarm_restore else {},
                name="portal-agent-connections",
                daemon=True,
            )
            try:
                worker.start()
            except RuntimeError:
                logger.exception("Could not start Portal Agent worker during %s", action)
                with self._lock:
                    self._issues = ["worker_failed"]
            else:
                started = True
        except OperatorHomesError:
            with self._lock:
                self._issues = ["operator_homes_unavailable"]
        finally:
            if not started:
                try:
                    if rollback is not None:
                        rollback()
                finally:
                    with self._lock:
                        self._busy = False

    def _status(self):
        with self._lock:
            snapshot, busy = self._snapshot, self._busy
            issues = list(self._issues)
            confirmation = self._confirmation
            restored = dict(self._restored)
            scanned_this_process = bool(snapshot)
            current_snapshot = snapshot
        generation = self._generation()
        installs = _installs(self.home)
        if self.http is None and not self.home.service_config.is_file():
            return {
                **public_status("uninitialized"),
                "service_home": str(self.home.root.resolve()),
                "document_root": str(default_document_root().resolve()),
                "scanned": bool(snapshot),
                "busy": busy,
                "clients": client_cards(
                    snapshot,
                    [],
                    scan_current=scanned_this_process,
                    current_snapshot=current_snapshot,
                ),
                "issues": issues,
                "confirmation": confirmation,
            }
        grant = load_scan_grant(self.home)
        snapshot = max((snapshot, read_snapshot(self.home)), key=snapshot_order)
        recovery_failed = bool(set(issues) & {
            "restore_project_denied", "restore_io_failed", "restore_failed",
        })
        if confirmation is None and not busy and not recovery_failed:
            confirmation, pending_issues = _pending_replacement_state(
                self.home, snapshot, grant, self.http,
            )
            if confirmation is None and generation:
                confirmation = _pending_restore_state(self.home, installs)
            if confirmation is not None:
                pending_issues = ["replacement_required", *pending_issues]
            issues = list(dict.fromkeys((*issues, *pending_issues)))
        location = (
            {"service_home": str(self.home.root.resolve())} if self.http is None
            else {"service_url": self.http.origin}
        )

        def mcp_matches(install, ref):
            return current_mcp_config_matches(
                self.home, install, ref, http_url=self.http.url if self.http else "",
            )

        managed = {}
        if generation:
            pending = []
            for item in installs:
                state = item.swarm_pending
                if state == "cleanup" or (state and item.swarm_restore):
                    pending.append({"host": item.host, "target": item.install_id, "state": state})
            managed = {
                "swarm_managed": True,
                "worker_connections": [
                    i.install_id for i in installs if i.worker_scoped and not i.swarm_pending
                ],
                "swarm_restore": [i.install_id for i in installs if i.swarm_restore],
                "swarm_pending": pending,
            }
        return dict(
            availability="ready",
            **location,
            **managed,
            scanned=bool(snapshot),
            auto_connect=grant.allowed and grant.auto_connect,
            busy=busy,
            clients=client_cards(
                snapshot, installs, grant, scan_current=scanned_this_process,
                restored=restored,
                local_home=self.home if self.http is None else None,
                mcp_matches=None if busy else mcp_matches,
                current_snapshot=current_snapshot,
            ),
            issues=issues,
            confirmation=confirmation,
        )

    def _skill_destinations(self, scope: Scope):
        """Resolve connected client cards to the skill libraries recorded at setup."""
        if self.http is not None or self._operator_token_db is None:
            return
        status = self._status()
        if status["busy"]:
            return
        seen = set()
        for client in status["clients"]:
            target = client.get("verify_target")
            if client["status"] != "connected" or not target or not _INSTALL_ID.fullmatch(target):
                continue
            install = _load_install(self.home, target)
            if not install or install.state != STATE_CONNECTED or install.swarm_pending:
                continue
            if install.host != client["host"] or HOSTS[install.host].skill_writer is None:
                continue
            if (install.actor.org, install.project) != (scope.org, scope.space):
                continue
            ref = install_instance_ref(install)
            if not Path(ref.config_root).is_absolute():
                continue
            library = skill_directory(install.host, Path(ref.config_root), ref.profile)
            if library in seen or not any(
                entry.get("layer") == "skill"
                and Path(entry.get("path", "")) == library / SKILL_NAME / "SKILL.md"
                for entry in install.entries
            ):
                continue
            # DSH Desktop and Web share one library, including when only one is connected.
            seen.add(library)
            yield client, install, library

    def skill_targets(self, scope: Scope, item: dict) -> list[dict]:
        try:
            return [
                {
                    "target": install.install_id, "host": install.host,
                    "variant": "" if install.host == "dsh" else client["variant"],
                    "label": client.get("label", ""),
                    "install_status": skill_install_status(library, item["name"], item["content"]),
                }
                for client, install, library in self._skill_destinations(scope)
            ]
        except (ConflictError, OSError, ValueError):
            # A busy or unavailable registry must not block preview and ZIP download.
            return []

    def install_skill(self, scope: Scope, item: dict, targets: list[str]) -> dict:
        """Install only the server-read draft. Each target succeeds or fails independently."""
        from jiuwen_memory.api import LocalTokenStore

        if not generated_skill_header_valid(item):
            raise ValidationError("Invalid generated skill metadata")
        if not isinstance(targets, list) or not 1 <= len(targets) <= 64:
            raise ValidationError("Expected distinct Agent targets")
        valid = all(isinstance(t, str) and _INSTALL_ID.fullmatch(t) for t in targets)
        if not valid or len(set(targets)) != len(targets):
            raise ValidationError("Expected distinct Agent targets")
        eligible = {
            record.install_id: (record, directory)
            for _, record, directory in self._skill_destinations(scope)
        }
        results = {}
        for target in targets:
            results[target] = "unavailable"
            if target not in eligible:
                continue
            record, directory = eligible[target]
            try:
                with (
                    lock_instances(self.home, covered_instances(record), timeout=0),
                    closing(LocalTokenStore(self._operator_token_db())) as store,
                ):
                    fresh = _verified_install_binding(self.home, store, target).install
                    if fresh != record or not current_mcp_config_matches(
                        self.home, fresh, install_instance_ref(fresh),
                    ):
                        continue
                    results[target] = install_skill_document(
                        directory, item["name"], item["content"],
                    )
            except (ConflictError, PermissionDeniedError):
                continue
            except (OSError, RuntimeError, ValueError):
                results[target] = "failed"
        return {"results": results}


if __name__ == "__main__":
    directory, operation, selection, *options = sys.argv[1:]
    replace_confirmed = bool(options and options[0] == "--replace-confirmed")
    if replace_confirmed:
        options.pop(0)
    replacement_token = ""
    if options and options[0] == "--replacement-token":
        options.pop(0)
        if not options:
            raise SystemExit("--replacement-token requires a value")
        replacement_token = options.pop(0)
    transport = options
    http = None
    restore = transport == ["--swarm-restore"]
    if transport and not restore:
        port, owner, host = transport
        http = HttpAgentTarget(int(port), Scope(**json.loads(owner)), host)
    if operation not in _WORKER_ACTIONS:
        raise SystemExit(2)
    worker_home = MemoryHome(Path(directory))
    if http is None:
        worker_home = worker_home.enter_background_directory(worker=True)
    result = run_action(
        worker_home,
        operation,
        selection,
        http,
        replace_confirmed=replace_confirmed,
        replacement_token=replacement_token,
        swarm_restore=restore,
    )
    sys.stdout.buffer.write(json.dumps(result).encode())
