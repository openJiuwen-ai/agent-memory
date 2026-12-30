# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""JiuwenSwarm EE data listener for AgentServer and configuration listener for Runtime."""

import hmac
import json
import logging
import os
import signal
import sys
import threading
import time
import uuid
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic
from urllib.parse import quote

import httpx
import yaml

from jiuwen_memory.api import (
    COLLECTIVE_MANAGER_ID,
    Modality,
    Scope,
    Surface,
    new_request_context,
    register_trusted_principal,
    resolve_deployment_context,
)
from jiuwen_memory.api.collective import (
    COLLECTIVE_MANAGEMENT_OPERATIONS,
    normalize_collective_coordinates,
    validate_collective_input,
)
from jiuwen_memory.common.embedder.base import EmbedderProducer
from jiuwen_memory.common.errors import (
    AuthenticationError,
    AutoExtractionDisabled,
    ModelDisabled,
    PermissionDeniedError,
    ValidationError,
)
from jiuwen_memory.common.security.types import Credentials, Role
from jiuwen_memory.config import ComponentConfig, ConfigSourceProducer
from jiuwen_memory.config.document_flag import should_write_document
from jiuwen_memory.config.host_schema import build_host_config_schema
from jiuwen_memory.config.host_snapshot import EmbedderChange, StaleRevision, deployment_defaults
from jiuwen_memory.storage.shadow import ShadowIndexProducer
from jiuwen_memory_adapter.jiuwenswarm.recall_contract import WORK_PREFETCH_POLICY
from jiuwen_memory_entry.core.api_contract import invoke_api, parse_request
from jiuwen_memory_entry.http_server.__main__ import (
    OFFLINE,
    HttpServer,
    bind_stop_check,
    cli_termination,
    load_config,
    load_layer,
    parse_content_length,
)
from jiuwen_memory_entry.http_server.recall_policy import WorkPrefetchPolicy

logger = logging.getLogger("agent_memory.http.recall_policy")
control_logger = logging.getLogger("agent_memory.http.control")

# Read only the shipped template, with no environment expansion or deployment overrides.
_TEMPLATE = Path(__file__).with_name("config.example.yml")
EE_CONFIG_SCHEMA = build_host_config_schema(
    yaml.safe_load(_TEMPLATE.read_text(encoding="utf-8"))["memory_api"]
)

_MEMORY_VERBS = COLLECTIVE_MANAGEMENT_OPERATIONS | {
    "add", "batch_add", "search", "get", "list", "evolve", "read_md_file",
    "edit_md_file", "delete_md_file", "profile-summary-prefetch",
}


class AgentServerIdentity:
    """Resolve a USER from the trusted upstream, independently of the target in the body."""

    def __init__(self, trusted, verb: str, gateway_key: str):
        self.gateway_key = gateway_key
        self.trusted = trusted
        self.verb = verb

    def mode(self) -> str:
        return self.trusted.mode()

    def authenticate(self, credentials: Credentials):
        # Verify the service before adding a dynamic user to the trusted registry.
        if self.verb not in _MEMORY_VERBS or not self.gateway_key or not hmac.compare_digest(
            self.gateway_key.encode(), credentials.api_key.encode(),
        ):
            raise AuthenticationError("Invalid internal request")
        headers = credentials.headers
        org = headers.get("x-org-id", "").strip()
        user = headers.get("x-principal-id", "").strip()
        space = headers.get("x-space-id", "").strip()
        if headers.get("x-principal-type") != "user" or user == COLLECTIVE_MANAGER_ID:
            raise AuthenticationError("Expected an AgentServer user")
        if any(not part or part == "default" or len(part) > 256 for part in (org, user, space)):
            raise AuthenticationError("Missing or invalid upstream identity")
        # Registration is idempotent and cannot assign a role supplied by a caller.
        register_trusted_principal(self.trusted, Scope(org=org, user=user), role="user")
        auth = self.trusted.authenticate(credentials)
        if auth.role is not Role.USER or auth.delegation_id:
            raise AuthenticationError("Expected a direct user")
        return replace(auth, actor=replace(auth.actor, space=space))


def _check_coordinates(actor: Scope, coordinates: dict[str, str]) -> None:
    # Collective dimensions do not include the user axis of the document Scope.
    prefix = quote(actor.user, safe="") + ":"
    if not coordinates or any(
        kind not in ("project", "team") or not key.startswith(prefix) or key == prefix
        for kind, key in coordinates.items()
    ):
        raise PermissionDeniedError("Collective dimension outside user scope")


def _membership_context(security, verb, payload):
    """Limit host management to the authenticated user's agents inside this Bot."""
    actor = security.auth.actor
    args = parse_request(verb, payload)
    dimension = args.get("dimension")
    if (
        args.get("operator_scope") is not None or dimension is None
        or (dimension.org, dimension.space) != (actor.org, actor.space)
    ):
        raise PermissionDeniedError("Invalid membership dimension")
    _check_coordinates(actor, {dimension.kind: dimension.id})
    members = args.get("members", ())
    if any(m.role != "member" or m.status != "active" for m in members):
        raise PermissionDeniedError("Only ordinary active members are supported")
    for scope in [m.scope for m in members] + list(args.get("targets", ())):
        if (
            (scope.org, scope.space, scope.user) != (actor.org, actor.space, actor.user)
            or not scope.agent or scope.session
        ):
            raise PermissionDeniedError("Member outside user scope")
    # As in Local, only the host can select the restricted roster manager.
    admin = replace(
        security.auth, actor=Scope(org=actor.org, user=COLLECTIVE_MANAGER_ID), role=Role.ADMIN,
    )
    return new_request_context(
        admin, surface=Surface.INTERNAL, peer=security.peer, request_id=security.request_id,
    )


def _requests_extraction(verb, args):
    metadata = args.get("system_metadata") or {}
    infer = metadata.get("infer", "sources" in metadata)
    if verb == "batch_add":
        return any(
            str((item.system_metadata or {}).get("infer", infer)).strip().lower() == "true"
            for item in args["items"]
        )
    return verb == "add" and str(infer).strip().lower() == "true"


class EnterpriseHttpServer(HttpServer):
    """Use the standard trusted gateway and keep host policy at the EE boundary."""

    host = None
    gateway_key = ""
    started = False

    @classmethod
    def _attach_work_prefetch(cls, server, policy):
        server.work_prefetch = policy
        logger.info(
            "Loaded policy=%s prefetch_top_k=%d source=%s",
            WORK_PREFETCH_POLICY, policy.top_k, policy.source,
        )
        return server

    @classmethod
    def build(cls, config, spaces=None, *, security_runtime=None):
        policy = WorkPrefetchPolicy.from_http_settings(config.settings.get("http", {}))
        server = super().build(config, spaces, security_runtime=security_runtime)
        return cls._attach_work_prefetch(server, policy)

    @classmethod
    def build_personal(cls, config, **kwargs):
        policy = WorkPrefetchPolicy.from_http_settings(config.settings.get("http", {}))
        server = super().build_personal(config, **kwargs)
        return cls._attach_work_prefetch(server, policy)

    def start(self):
        # Managed bootstrap starts the runtime before marking a generation known-good.
        if not self.started:
            super().start()
            self.started = True

    def close(self, *, wait=True):
        if self.host and self.host.server is self:
            self.host.drain()
        super().close(wait=wait)

    def request_authenticator(self, verb):
        return AgentServerIdentity(self.authenticator, verb, self.gateway_key)

    def bind_request_collective(self, security, credentials, coordinates, verb, payload):
        if verb in COLLECTIVE_MANAGEMENT_OPERATIONS:
            raise PermissionDeniedError("Membership requests cannot bind document coordinates")
        coordinates = normalize_collective_coordinates(coordinates)
        _check_coordinates(security.auth.actor, coordinates)
        bound = super().bind_request_collective(security, credentials, coordinates, verb, payload)
        if verb != "add" or set(coordinates) != {"project", "team"}:
            return bound
        metadata = payload.get("system_metadata") if isinstance(payload, dict) else None
        if not isinstance(metadata, dict) or metadata.get("record_kind") != "personal_daily":
            return bound
        # Only this gateway knows how it namespaces collective dimensions. The ordinary
        # project is derived from the verified binding, never from tool arguments.
        prefix = quote(bound.auth.actor.user, safe="") + ":"
        project = coordinates["project"].removeprefix(prefix)
        if (
            project in {".", ".."} or project.strip() != project
            or any(c in project for c in "/\\\0")
        ):
            raise PermissionDeniedError("Invalid project binding")
        return new_request_context(
            bound.auth, surface=bound.surface, peer=bound.peer, request_id=bound.request_id,
            attributes={**bound.attributes, "collective.ordinary_project": project},
        )

    def _check_write(self, verb, args):
        if verb == "add" and "sources" in (args.get("system_metadata") or {}):
            validate_collective_input(
                args["content"], args.get("source", Modality.TEXT),
                args.get("assets"), args.get("continuity"),
            )
        if self.host.source.fetch("host.llm_enabled") == "false":
            raise ModelDisabled("MODEL_DISABLED")
        if (
            self.host.source.fetch("host.auto_extract") == "false"
            and _requests_extraction(verb, args)
        ):
            raise AutoExtractionDisabled("AUTO_EXTRACTION_DISABLED")

    def invoke_memory_request(self, verb, payload, security, *, headers=None):
        if self.host and verb in {"add", "batch_add", "evolve"}:
            return invoke_api(self.api, verb, payload, security, check_request=self._check_write)
        if verb in COLLECTIVE_MANAGEMENT_OPERATIONS:
            security = _membership_context(security, verb, payload)
        if verb != "search" or not self.work_prefetch.matches(headers, payload):
            return super().invoke_memory_request(verb, payload, security, headers=headers)

        policy = self.work_prefetch
        started = monotonic()
        logger.info(
            "request_id=%s policy=%s request_top_k=%d effective_top_k=%d source=%s",
            security.request_id, WORK_PREFETCH_POLICY, payload["top_k"],
            policy.top_k, policy.source,
        )
        result = super().invoke_memory_request(
            verb, {**payload, "top_k": policy.top_k}, security, headers=headers,
        )
        logger.info(
            "request_id=%s effective_top_k=%d returned_count=%d elapsed_ms=%.1f",
            security.request_id, policy.top_k, len(result["items"]), (monotonic() - started) * 1000,
        )
        return result

    def request_protection(self):
        if self.host:
            # The EE handler holds the concurrency slot across the entire request.
            return {"limiter": self.host.active_limiter}
        return super().request_protection()

    def handler_cls(self):
        host = self.host
        if host is None:
            return super().handler_cls()

        class Handler(super().handler_cls()):
            def handle_post(self):
                with host.request() as admitted:
                    if not admitted:
                        error = "BackendError" if host.stopping else "RateLimitedError"
                        return self.send_api_error(error, request_id=uuid.uuid4().hex)
                    return super().handle_post()

        setattr(Handler, "do_POST", Handler.handle_post)
        return Handler


def _params(context, namespace, reference):
    if isinstance(reference, str):
        return context.lookup(namespace, reference).params
    return (reference.get("params") or {}) if isinstance(reference, dict) else {}


def _index_component(context):
    if should_write_document(context.globals.get("write_document")):
        return "shadow_index", "default"
    return "constructor", context.lookup("engine", "default").params.get("index_builder")


def _prepare_retrieval(memory, desired, native):
    """Follow the same named or inline dependencies as the assembled engine."""
    engine = native.lookup("engine", "default").params
    reference = engine.get("retriever")
    retriever = _params(native, "retriever", reference)
    if "embedder" in desired:
        evolver = _params(native, "evolver", engine.get("evolver"))
        index = _index_component(native)
        consumers = [
            index,
            ("query_parser", retriever.get("query_parser")),
            ("dedup", evolver.get("dedup")),
        ]
        if index[0] == "constructor" and evolver.get("index_builder") != index[1]:
            consumers.append(("constructor", evolver.get("index_builder")))
        for namespace, consumer in consumers:
            if _params(native, namespace, consumer).get("embedder") != "default":
                raise ValidationError(f"{namespace} must reference embedder.default")
    # The parsed context is a copy. Remove the local override from the actual YAML layer.
    if "rerank_enabled" in retriever:
        if isinstance(reference, str):
            instance = memory["retriever"][reference]
        else:
            instance = memory["engine"]["default"]["params"]["retriever"]
        globals_ = memory.setdefault("globals", {})
        globals_["rerank_enabled"] = instance["params"].pop("rerank_enabled")
    return retriever


def _prepare_deployment(memory, desired, schema=None):
    """Keep native defaults for later comparisons, overriding only supplied settings."""
    native = resolve_deployment_context(memory)
    retriever = _prepare_retrieval(memory, desired, native)
    globals_ = memory.setdefault("globals", {})
    defaults = deployment_defaults(
        globals_, retriever, native.globals, EE_CONFIG_SCHEMA if schema is None else schema,
    )
    if "rerank_enabled" in desired:
        globals_["rerank_enabled"] = desired["rerank_enabled"]
    return defaults


def build_server(config_path, key, host=None, desired=None):
    layer = load_layer(config_path)
    memory = layer["memory_api"]
    authenticator = memory["security"]["default"]["params"]["authenticator"]
    if authenticator["target"] != "trusted":
        raise ValueError("Internal EE memory requires trusted authentication")
    authenticator["params"] = {"gateway_key": key, "key_store": {"target": "memory"}}
    if host:
        host.deployment_defaults = _prepare_deployment(memory, desired, host.schema)
        embedder = desired.get("embedder")
        if embedder:
            memory.setdefault("globals", {})["embedder_dim"] = embedder["dimension"]
            instances = memory.setdefault("embedder", {})
            spec = instances.get("default")
            if not isinstance(spec, dict):
                spec = instances["default"] = {}
            spec["target"] = embedder["target"]
            params = spec.get("params") or {}
            # A local dimension would shadow the template dimension in globals.
            params.pop("embedder_dim", None)
            params.update({"embedder_" + k: embedder[k] for k in ("api_key", "model", "base_url")})
            spec["params"] = params
    config = replace(load_config([OFFLINE, layer]), config_paths=(config_path,))
    if host:
        server = EnterpriseHttpServer.build_personal(
            config, store=host, llm_instances=("default",), authorize=lambda *_: False
        )
        runtime = server.security_runtime
        host.bind_deployment_guard(runtime.workload_guard)
        host.bind_deployment_limiter(runtime.rate_limiter)
        server.host = host
    else:
        server = EnterpriseHttpServer.build(config)
    server.gateway_key = key
    server.portal_enabled = False
    return server


def _configure_control_logging():
    # The SDK configures its parent logger only when the first snapshot is assembled.
    control_logger.setLevel(logging.INFO)
    control_logger.propagate = False
    if not control_logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
        control_logger.addHandler(handler)


def _log_activation(status):
    if status["apply_state"] == "apply_failed":
        control_logger.info(
            "Remote configuration failed. Restored local LKG release_revision=%d. Opening :8137.",
            status["applied_release_revision"],
        )
    elif status["apply_state"] == "synced":
        control_logger.info(
            "First configuration active, release_revision=%d. Opening :8137.",
            status["applied_release_revision"],
        )


def _apply_remote_snapshot(host, body):
    if not isinstance(body, dict):
        raise ValueError("invalid snapshot")
    uid = body.get("pod_uid")
    if not isinstance(uid, str) or not uid.strip():
        raise StaleRevision
    if body.keys() != {"release_revision", "snapshot_hash", "desired_config", "pod_uid"}:
        raise ValueError("invalid snapshot fields")
    return host.apply_host_snapshot(
        body["release_revision"], body["snapshot_hash"], body["desired_config"], pod_uid=uid,
        on_activation=_log_activation,
    )


def control_handler(host, token):
    class Control(BaseHTTPRequestHandler):
        timeout = 5

        def reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def authorized(self):
            return hmac.compare_digest(
                self.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()
            )

        def handle_get(self):
            if not self.authorized():
                return self.reply(403, {})
            if self.path == "/internal/v1/config/schema":
                return self.reply(200, host.schema)
            if self.path != "/internal/v1/config/status":
                return self.reply(404, {})
            return self.reply(200, host.status())

        def handle_post(self):
            if not self.authorized():
                return self.reply(403, {})
            if self.path != "/internal/v1/config/apply":
                return self.reply(404, {})
            code, length = parse_content_length(self.headers)
            if code != 200:
                return self.reply(code, {})
            try:
                body = json.loads(self.rfile.read(length))
                status = _apply_remote_snapshot(host, body)
            except StaleRevision:
                return self.reply(409, {"detail": "STALE_REVISION"})
            except EmbedderChange as error:
                return self.reply(422, {"detail": str(error)})
            except Exception:
                return self.reply(400, {"detail": "CONFIG_APPLY_FAILED"})
            return self.reply(200, status)

        def log_message(self, *args):
            pass

    setattr(Control, "do_GET", Control.handle_get)
    setattr(Control, "do_POST", Control.handle_post)
    return Control


def _log_reconcile_error(state: int | str, waiting: bool) -> None:
    if isinstance(state, str):
        control_logger.warning("Reconcile failed (%s). Retrying.", state)
    elif state == 503 and waiting:
        control_logger.info(
            "Reconcile HTTP 503. Waiting for the first configuration to be published "
            "in the admin console. :8137 is not open yet."
        )
    elif state == 503:
        control_logger.info("Reconcile HTTP 503. Keeping the active configuration. Retrying.")
    elif state == 403:
        control_logger.warning(
            "Reconcile HTTP 403. Authentication or Pod identity rejected. "
            "Check AGENT_MEMORY_CONTROL_TOKEN and Pod identity. Retrying."
        )
    else:
        control_logger.warning("Reconcile HTTP %d. Retrying.", state)


def reconcile(host, token, stopped):
    base_url = os.environ["AGENT_RUNTIME_URL"].rstrip("/")
    url = f"{base_url}/api/v1/config-plane/reconcile"
    deadline = time.monotonic() + 15
    retry_delay = 2
    last_state = None
    last_restore_error = None
    with httpx.Client(trust_env=False, timeout=3) as client:
        while not stopped.is_set():
            state = None
            try:
                response = client.post(
                    url, headers={"Authorization": f"Bearer {token}"}, json=host.status()
                )
                snapshot = response.raise_for_status().json()
                if snapshot:
                    _apply_remote_snapshot(host, snapshot)
            except httpx.HTTPStatusError as exc:
                state = exc.response.status_code
            except Exception as exc:
                state = type(exc).__name__
            waiting = host.server is None
            current = (state, waiting) if state == 503 else state
            if state is not None and current != last_state:
                _log_reconcile_error(state, waiting)
            last_state = current
            good = host.good
            if good and not host.server and time.monotonic() >= deadline:
                try:
                    restored = host.restore_last_good()
                except Exception as exc:
                    # Local retries must not reset the ongoing Runtime outage warning.
                    error = type(exc).__name__
                    if error != last_restore_error:
                        control_logger.warning("Local LKG restore failed (%s). Retrying.", error)
                        last_restore_error = error
                    # Back off expensive local startup only. Keep polling Runtime every second.
                    deadline = time.monotonic() + retry_delay
                    retry_delay = min(30, retry_delay * 2)
                else:
                    if restored and not stopped.is_set():
                        control_logger.info(
                            "Timed out waiting for a configuration snapshot. "
                            "Restored local LKG release_revision=%d. Opening :8137.",
                            good["release_revision"],
                        )
            stopped.wait(30 if host.server else 1)


def _deployment_embedder(context):
    reference = _params(context, *_index_component(context)).get("embedder")
    if isinstance(reference, str):
        spec = context.lookup("embedder", reference)
        name, provider, settings = reference, spec.target, spec.params
    elif isinstance(reference, dict):
        name = reference.get("name", "")
        provider, settings = reference.get("target"), reference.get("params") or {}
    else:
        return None
    component = ComponentConfig(settings, context, provider, name)
    model, dimension = EmbedderProducer.inspect_config(provider, "vector_identity", component)
    if not isinstance(model, str) or not model.strip():
        return None
    if isinstance(dimension, bool) or not isinstance(dimension, int) or dimension <= 0:
        return None
    return dict(provider=provider, model=model, dimension=dimension)


def vector_baseline(config_path):
    """Ask the deployed plugins for their effective identity and read-only index probe."""
    context = resolve_deployment_context(load_layer(config_path)["memory_api"])
    try:
        source = ConfigSourceProducer.build_named("default", context)
        ConfigSourceProducer.put("default", source, ctx=context)
        identity = _deployment_embedder(context)
    except (ValidationError, OSError, ValueError):
        return None, lambda: None
    shadow = context.namespaces.get("shadow_index", {}).get("default")
    if not shadow or not should_write_document(context.globals.get("write_document")):
        indexed = {"true": True, "false": False}.get(os.getenv("AGENT_MEMORY_VECTOR_INDEX"))
        return identity, lambda: indexed
    component = ComponentConfig(shadow.params, context, shadow.target, "default")
    try:
        probe = ShadowIndexProducer.inspect_config(shadow.target, "vector_index_probe", component)
    except (ValidationError, OSError, ValueError):
        return identity, lambda: None
    return identity, probe


def main(config_path: str) -> None:
    from jiuwen_memory.config.host_snapshot import HostSnapshots

    os.umask(0o077)
    key = os.environ.get("JIUWEN_MEMORY_API_KEY", "").strip()
    if os.environ.get("JIUWEN_MEMORY_EE_INTERNAL") != "true" or not key:
        raise ValueError("Internal EE memory requires an AgentServer gateway key")
    token = os.environ.get("AGENT_MEMORY_CONTROL_TOKEN", "").strip()
    if not token and not os.getenv("AGENT_RUNTIME_URL"):
        with cli_termination():
            build_server(config_path, key).serve("0.0.0.0", 8137)
        return
    if not token or token == key:
        raise ValueError("Independent memory control token required")
    if not os.getenv("AGENT_RUNTIME_URL", "").strip():
        raise ValueError("Managed memory requires AGENT_RUNTIME_URL")
    name = os.getenv("POD_NAME", "").strip()
    uid = os.getenv("POD_UID", "").strip()
    if not name or not uid:
        raise ValueError("Managed memory requires POD_NAME and POD_UID")
    base_embedder, index_probe = vector_baseline(config_path)
    host = HostSnapshots(
        "/app/agent-memory/data/.host", name, uid,
        lambda owner, config: build_server(config_path, key, owner, config),
        index_probe=index_probe, base_embedder=base_embedder, schema=EE_CONFIG_SCHEMA,
        pvc=os.environ.get("AGENT_MEMORY_PVC") == "true",
    )
    stopped = threading.Event()

    def stop(*_):
        host.stop_admission()
        stopped.set()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    _configure_control_logging()
    with ThreadingHTTPServer(("0.0.0.0", 8138), control_handler(host, token)) as control:
        control.daemon_threads = False
        listener = threading.Thread(target=control.serve_forever, args=(0.1,))
        worker = threading.Thread(target=reconcile, args=(host, token, stopped))
        control_logger.info(
            "Control plane listening on :8138. Waiting for a configuration snapshot. "
            ":8137 is not open yet."
        )
        listener.start()
        worker.start()
        serving = False
        try:
            while not host.server and not stopped.wait(0.2):
                pass
            if stopped.is_set():
                return

            # The HTTP listener closes its socket and joins workers before calling close().
            with bind_stop_check(stopped.is_set):
                serving = True
                host.server.serve("0.0.0.0", 8137)
        finally:
            stop()
            control.shutdown()
            listener.join()
            worker.join()
            if not serving:
                # SIGTERM can race the first assembly in either control thread.
                host.drain()
                if host.server:
                    host.server.close(wait=True)


if __name__ == "__main__":
    main(sys.argv[1])
