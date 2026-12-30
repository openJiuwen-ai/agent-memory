"""AutoSwarm's host-owned HTTP service, using the shared HttpServer assembly."""

import dataclasses
import hashlib
import json
import re
import threading
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit

from jiuwen_memory.api import (
    AuthenticationError,
    Credentials,
    Scope,
    Surface,
    ValidationError,
    document_llm_instances,
    open_file_overlay,
)
from jiuwen_memory_adapter.jiuwenswarm.pipeline_profiles import configure_document_pipelines
from jiuwen_memory_entry.core.auth_middleware import authenticated
from jiuwen_memory_entry.http_server.__main__ import HttpServer, load_config
from jiuwen_memory_entry.local.home import MemoryHome, ModelSettings, init_home
from jiuwen_memory_entry.local.hooks import (
    CaptureRequest,
    HookService,
    InstallPolicy,
    RecallExecutor,
    RecallRequest,
)
from jiuwen_memory_entry.local.install import (
    Installation,
    InstanceRef,
    _load_install,
    _update_record,
    select_install,
    step_connector,
    step_install_id,
    step_token,
)
from jiuwen_memory_entry.local.locks import file_lock
from jiuwen_memory_entry.local.swarm_model import load_service_settings
from jiuwen_memory_entry.local.turns import TurnStore

from . import experience, profile
from .continuity import TaskContinuity
from .model_defaults import initialize_model_defaults
from .portal import HTTPPortal


class _InstallationBinding(NamedTuple):
    """Field order is part of the binding ID stored in queued trajectories."""

    install_id: str
    actor: Scope
    project: str
    connector_id: str
    host: str
    instance: InstanceRef | None


def _installation_binding(install: Installation) -> _InstallationBinding:
    return _InstallationBinding(
        install_id=install.install_id,
        actor=install.actor,
        project=install.project,
        connector_id=install.connector_id,
        host=install.host,
        instance=install.instance,
    )


def _binding_id(install):
    """Identify the original destination across restarts, independently of capture policy."""
    binding = json.dumps(_installation_binding(install), sort_keys=True, default=dataclasses.asdict)
    return hashlib.sha256(binding.encode("utf-8")).hexdigest()


class _AutoSwarmServer(HttpServer):
    """Expose the managed server capabilities needed by installed AutoSwarm Hooks."""

    @property
    def space_maintenance(self):
        return self._runtime.space_maintenance

    def authenticate(self, credentials):
        with self.request_context(credentials) as security:
            return security

    def request_context(self, credentials):
        return authenticated(
            self.authenticator, credentials, audit=self.audit, limiter=self.rate_limiter,
            workload_guard=self.workload_guard, surface=Surface.HTTP,
        )

    def write_captured_user_profile(self, *args, **kwargs):
        return self._runtime.write_captured_user_profile(*args, **kwargs)


class HTTPMemory:
    """One owner per memory directory, shared by every Desk runner and Portal tab."""

    def __init__(self, root):
        self.home = MemoryHome(Path(root).expanduser().resolve())
        self.lock = threading.RLock()
        self.runtime = None
        self.portal = None
        self.turns = None
        self.executors = []
        self._lease = None
        self._installs = {}
        self._task_installs = set()
        self.continuity = TaskContinuity(self.home.data_dir / "autoswarm-tasks")
        try:
            self.home.root.mkdir(parents=True, exist_ok=True)
            self.home.run_dir.mkdir(parents=True, exist_ok=True)
            # Share one HTTP runtime per storage directory, even across Desk homes.
            lease = file_lock(self.home.run_dir / "autoswarm-http.lock", timeout=1)
            lease.__enter__()
            self._lease = lease
            if not self.home.service_config.is_file():
                init_home(
                    self.home, document_root=self.home.root / "documents",
                    model=ModelSettings(use_hashing_embedder=True),
                )
            # Assemble the existing named experience profile once; extraction still only
            # runs for eligible trajectories. This avoids replacing a live Portal runtime.
            experience.configure(self.home)
            settings = load_service_settings(self.home)
            memory = configure_document_pipelines(settings["memory_api"])
            self.settings = settings
            store = open_file_overlay(memory, [str(self.home.service_config.resolve())])
            config = load_config([{**settings, "memory_api": memory}])
            self.runtime = _AutoSwarmServer.build_personal(
                config, store=store, llm_instances=document_llm_instances(memory),
                authorize=self._authorize_configuration,
            )
            self.runtime.start()
            self.turns = TurnStore(self.home.data_dir / "autoswarm_turns.db")
            self.executors = [RecallExecutor(), *[RecallExecutor(max_workers=2) for _ in range(3)]]
        except BaseException:
            self.close()
            raise

    def _authorize_configuration(self, security, operation):
        # Credential sources are registered by this host, never by HTTP arguments.
        actors = [install.actor for install, _ in tuple(self._installs.values())]
        return bool(
            security.auth.actor in actors and not security.auth.delegation_id
            and operation in {"read", "write", "update_defaults_if"}
        )

    def _installation(self, workspace, install_id=None):
        root = str(Path(workspace).expanduser().resolve()) if workspace else ""
        key = root or install_id or ""
        if key in self._installs:
            return self._installs[key]
        install = select_install(
            self.home, "autoswarm", project_root=root,
            install_id=install_id if not root else None,
        )
        if install is None:
            if install_id and not root:
                raise ValidationError("Retained HTTP installation was not found")
            install = step_install_id(
                self.home, "autoswarm", capture="all",
                project=None if root else "default",
                org=self.settings.get("local", {}).get("org", "local"),
                instance=InstanceRef("autoswarm", str(Path.home().resolve()), project_root=root),
            )
        if install.state not in {"connected", "installing"}:
            raise ValidationError("AutoSwarm memory installation is disconnected")
        token = step_token(self.home, install)
        actor = install.actor
        maintenance = self.runtime.space_maintenance
        maintenance.ensure_membership(actor.org, install.project, actor)
        target = self.settings["memory_api"]["globals"]["experience"].get("default_space", "own")
        maintenance.ensure_editor_membership(
            actor.org, install.project if target == "own" else target, actor,
        )
        if install.state != "connected":
            install = _update_record(self.home, install, state="connected")
        self._installs[key] = (install, token)
        return install, token

    def _portal_installation(self, install_id):
        """Revalidate only the identity bound when this Portal tab was opened."""
        install = _load_install(self.home, install_id)
        if install is None or install.host != "autoswarm" or install.state != "connected":
            return None
        try:
            token = (self.home.installs_dir / install.install_id / "token").read_text(
                encoding="utf-8",
            ).strip()
            security = self.runtime.authenticate(Credentials(api_key=token))
        except (OSError, UnicodeError, AuthenticationError):
            return None
        return (install, token) if security.auth.actor == install.actor else None

    def _experience_installation(self, workspace, install_id, *, query):
        """Resolve an existing binding without provisioning credentials or space membership."""
        root = str(Path(workspace).expanduser().resolve()) if workspace else ""
        if query and not install_id:
            install = select_install(self.home, "autoswarm", project_root=root)
        else:
            if not isinstance(install_id, str) or not re.fullmatch(
                r"autoswarm-[A-Za-z0-9_-]+", install_id,
            ):
                return None
            install = select_install(self.home, "autoswarm", install_id=install_id)
        if install is None or install.state != "connected":
            return None
        if workspace is not None and (
            not install.instance or install.instance.project_root != root
        ):
            return None
        cached = self._installs.get(root or install.install_id)
        if cached and cached[0].install_id == install.install_id:
            if _installation_binding(cached[0]) != _installation_binding(install):
                return None
        return install

    def _experience(self, payload, workspace, install_id):
        query = payload.keys() == {"query"}
        binding = payload.pop("installation_binding", None)
        install = self._experience_installation(workspace, install_id, query=query)
        if install is None or (not query and binding != _binding_id(install)):
            if query:
                raise ValidationError("AutoSwarm experience installation is unavailable")
            experience.validate_trajectory(payload)
            # Settle orphaned jobs even if a new installation later uses the same workspace.
            return experience.skipped("installation_unavailable")
        path = self.home.installs_dir / install.install_id / "token"
        try:
            token = path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as error:
            raise AuthenticationError("AutoSwarm installation authentication failed") from error
        with self.runtime.request_context(Credentials(api_key=token)) as security:
            if security.auth.actor != install.actor:
                raise AuthenticationError("AutoSwarm installation authentication failed")
            current = self._require_current_installation(install)
            result = experience.handle_http(
                self.runtime.api, security, payload,
                project=current.project, capture=current.capture,
                deployment=self.settings["memory_api"]["globals"]["experience"],
            )
            return {**result, "install_id": current.install_id}

    def call(self, action, payload=None, *, model_source=None, install_id=None):
        payload = dict(payload or {})
        with self.lock:
            workspace = payload.pop("workspace", None)
            task_session = payload.pop("task_session", "")
            task_main = payload.pop("task_main", False)
            if action == "experience":
                return self._experience(payload, workspace, install_id)
            install, token = self._installation(workspace, install_id)
            with self.runtime.request_context(Credentials(api_key=token)) as security:
                project = install.project
                scope = Scope(org=install.actor.org, space=project)
                if action in {"ensure", "portal"}:
                    result = {"home": str(self.home.root), "scope": dataclasses.asdict(scope),
                              "installation_binding": _binding_id(install),
                              "install_id": install.install_id, "connection": "http"}
                    if action == "portal":
                        if self.portal is None:
                            self.portal = HTTPPortal(
                                self.runtime, self._portal_installation, self.home.data_dir,
                            )
                        target = self.settings["memory_api"]["globals"]["experience"].get(
                            "default_space", "own",
                        )
                        result["url"] = self.portal.issue_launch_url(
                            install, token, project if target == "own" else target,
                        )
                        address = urlsplit(result["url"])
                        result["origin"] = f"{address.scheme}://{address.netloc}"
                    return result
                if action in {"recall", "capture"}:
                    initialize_model_defaults(
                        self.home, self.runtime.configuration, security, model_source,
                    )
                    # Capture can change while the HTTP runtime keeps this installation cached.
                    install = self._require_current_installation(install)
                    policy = InstallPolicy(
                        install.install_id, install.connector_id, install.capture,
                        project, (project,), install.actor.org,
                        actor=install.actor, host=install.host,
                    )
                    hook = HookService(
                        self.runtime.api, self.turns, policy,
                        executor=self.executors[0], profile_executor=self.executors[1],
                        summary_executor=self.executors[2], space_executor=self.executors[3],
                        write_captured_user_profile=self.runtime.write_captured_user_profile,
                    )
                    payload.pop("scene", None)
                    payload["project"] = project
                    if action == "recall":
                        # Preserve ordinary project recall without task-binding tools.
                        value = hook.recall(security, RecallRequest(**payload), include_tasks=False)
                    else:
                        value = hook.capture(security, CaptureRequest(**payload))
                    result = dataclasses.asdict(value)
                    result["installation_binding"] = _binding_id(install)
                    if action == "recall" and payload.get("prompt"):
                        try:
                            result["experience_items"] = experience.handle_http(
                                self.runtime.api, security, {"query": payload["prompt"]},
                                project=project, capture=install.capture,
                                deployment=self.settings["memory_api"]["globals"]["experience"],
                            )["items"]
                        except Exception:  # noqa: BLE001 - experience must not break ordinary recall
                            result["experience_recall"] = "unavailable"
                    capture_task = task_main and install.capture in {"task", "all"}
                    if task_session and action == "recall":
                        try:
                            self._prepare_tasks(install)
                            result["task_context"] = self.continuity.recall(
                                self.runtime.api, security, install, task_session,
                                payload.get("prompt", ""), recover=capture_task,
                            )
                        except Exception as error:  # noqa: BLE001 - ordinary recall remains usable
                            result["task_recall"] = "unavailable"
                            result["task_error"] = type(error).__name__
                    if capture_task and task_session and action == "capture":
                        try:
                            self._prepare_tasks(install)
                            result["task_checkpoint"] = self.continuity.checkpoint(
                                self.runtime.api, security, install, task_session,
                                payload["turn_id"], payload.get("prompt", ""), payload["answer"],
                            )
                        except Exception as error:  # noqa: BLE001 - durable request is retried later
                            result["task_checkpoint"] = {
                                "status": "unconfirmed", "error_code": type(error).__name__,
                            }
                elif action == "continuity-task":
                    if not task_main or not task_session:
                        raise ValidationError(
                            "Task management requires an authorized main conversation",
                        )
                    self._prepare_tasks(install)
                    result = self.continuity.manage(
                        self.runtime.api, security, install, task_session,
                        payload["turn_id"], payload["request"],
                    )
                elif action in {"profile-search", "profile-review"}:
                    self._require_current_installation(install)
                    result = profile.handle_http(
                        self.runtime.api, security, install, action, payload,
                    )
                else:
                    raise ValidationError("Unknown AutoSwarm HTTP operation")
                result["install_id"] = install.install_id
                return result

    def _require_current_installation(self, install):
        current = select_install(self.home, "autoswarm", install_id=install.install_id)
        if current is None or current.state != "connected":
            raise ValidationError("AutoSwarm installation is disconnected or its binding changed")
        if _installation_binding(current) != _installation_binding(install):
            raise ValidationError("AutoSwarm installation is disconnected or its binding changed")
        return current

    def _prepare_tasks(self, install):
        self._require_current_installation(install)
        if install.install_id not in self._task_installs:
            self.runtime.space_maintenance.register_continuity_connector(
                install.connector_id, install.actor, install.project, source_app=install.host,
            )
            step_connector(self.home, install)
            self._task_installs.add(install.install_id)

    def close(self):
        with self.lock:
            if self.portal is not None:
                self.portal.close()
                self.portal = None
            for executor in self.executors:
                executor.close(wait=True)
            self.executors = []
            if self.turns is not None:
                self.turns.close()
                self.turns = None
            if self.runtime is not None:
                self.runtime.close(wait=True)
                self.runtime = None
            if self._lease is not None:
                self._lease.__exit__(None, None, None)
                self._lease = None
