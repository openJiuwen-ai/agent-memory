"""MCP bridge: remote service when configured, local service otherwise (F17 D10).

Remote mode keeps the existing behaviour (``AGENT_MEMORY_URL`` + ``AGENT_MEMORY_API_KEY``).
Local mode discovers an already running service, authenticates
with the install token named by ``JIUWEN_MEMORY_INSTALL`` and keeps a lease alive so the
service stays up while this host runs. Agents may close tasks through their own
active bindings; cross-connector binding management and attach remain unavailable.
"""

import asyncio
import json
import logging
import math
import os
import threading
import time
from ipaddress import ip_address
from os import _exit
from pathlib import Path
from typing import NoReturn
from urllib.parse import urlsplit

import httpx

from jiuwen_memory_adapter.continuity import tool_schemas
from jiuwen_memory_adapter.continuity.client import (
    ContinuityClient,
    PortalAgentClient,
    _AuthenticationRejected,
    _LocalAgentClient,
)

logger = logging.getLogger(__name__)

_ADMIN_OPERATIONS = frozenset({"attach"})
_LEASE_SECONDS = 20.0
_REJECTED_LEASE_BACKOFF = 120.0
_CONNECT_WAIT_SECONDS = 15.0
_CONNECT_RETRY_SECONDS = 0.25
_CONNECT_WAIT_ENV = "JIUWEN_MEMORY_MCP_CONNECT_WAIT"
_SCOPE_TOOLS = frozenset({
    "agent_memory_add",
    "agent_memory_continuity_task",
    "agent_memory_continuity_relation",
    "agent_memory_continuity_recover",
})
_CORE_TOOL_ROUTES = {
    "memory_add": "add",
    "memory_search": "search",
    "task_add": "add",
    "task_search": "search",
    "task_manage": "continuity_task",
}
_RESULT_TOOLS = frozenset({
    "memory_add", "memory_search", "task_add", "task_search", "task_manage",
})
_LOCAL_TOOL_FIELDS = {
    "memory_add": (("content",), ()),
    "memory_search": (("query",), ("top_k",)),
    "task_add": (("content", "task_id", "binding_id", "event_id"), ()),
    "task_search": (("task_id", "query"), ("top_k", "duty")),
}
# operation -> (required fields, optional fields); operation itself is implicit.
_TASK_OPERATION_FIELDS = {
    "find": ((), ("query", "top_k", "context_id")),
    "get": (("task_id",), ()),
    "create": (("request_id", "title", "description"), ("parent_task_id",)),
    "bind": (
        ("request_id", "task_id", "expected_revision", "context_id"),
        (),
    ),
    "unbind": (
        ("request_id", "task_id", "expected_revision", "binding_id"),
        ("reason",),
    ),
    "close": (
        ("request_id", "task_id", "expected_revision", "binding_id", "reason"),
        (),
    ),
}


class _Lease:
    """Renew the local service lease in the background until closed."""

    def __init__(self, connection, client_id: str) -> None:
        self._connection = connection
        self._client_id = client_id
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._started = False

    def start(self) -> None:
        self._connection.lease_service(self._client_id)
        self._started = True
        self._thread.start()

    def _run(self) -> None:
        from jiuwen_memory_entry.local.client import LeaseUnauthorized

        rejected = False
        while not self._stop.wait(_LEASE_SECONDS):
            try:
                self._connection.lease_service(self._client_id)
                rejected = False
            except LeaseUnauthorized:
                if not rejected:
                    logger.warning("Local memory lease rejected; check installation credentials")
                rejected = True
            except Exception:
                logger.warning("continuity lease renewal failed", exc_info=True)

    def close(self) -> None:
        self._stop.set()
        if self._started:
            try:
                self._connection.release_service(self._client_id)
            except Exception:
                logger.debug("continuity lease release failed", exc_info=True)


class _LocalConnection:
    def __init__(
        self, discovery, home, token: str, install_id: str, connector_id: str = "",
        hooks: bool = False, default_scope: dict | None = None, source_app: str = "",
        actor: dict | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._rotation_lock = threading.Lock()
        self._closed = False
        self._actor = actor
        self.home = home
        self.discovery = discovery
        self.token = token
        self.install_id = install_id
        self.connector_id = connector_id
        self.hooks = hooks
        self.default_scope = default_scope
        self.source_app = source_app
        self.base_url = ""
        self._continuity = None
        self._continuity_refs: dict[int, int] = {}
        self._retired_continuity = []
        self._service = None
        self._replace_clients(discovery, token)
        # A verification process can run alongside the host's bridge for this installation.
        self.lease = _Lease(self, f"{install_id}:{os.getpid()}")

    def _replace_clients(self, discovery, token: str) -> None:
        from jiuwen_memory_entry.local.client import ServiceClient

        old = self._continuity
        base_url = f"http://127.0.0.1:{discovery.port}"
        service = ServiceClient(discovery, token)
        client_type = (
            _LocalAgentClient
            if self.source_app and self.source_app != "jiuwenswarm" else ContinuityClient
        )
        continuity = client_type(base_url, token, trust_env=False)
        self.discovery = discovery
        self.token = token
        self.base_url = base_url
        self._service = service
        self._lease_retry_after = 0.0
        self._rotated_from = None
        self._continuity = continuity
        if old is not None:
            if self._continuity_refs.get(id(old), 0):
                self._retired_continuity.append(old)
            else:
                self._close_continuity(old)

    @staticmethod
    def _close_continuity(client) -> None:
        try:
            client.close()
        except Exception:
            logger.debug("continuity client close failed", exc_info=True)

    def _acquire_continuity(self):
        with self._lock:
            client = self._continuity
            if self._closed or client is None:
                return None
            key = id(client)
            self._continuity_refs[key] = self._continuity_refs.get(key, 0) + 1
            return client

    def _release_continuity(self, client) -> None:
        retired = None
        with self._lock:
            key = id(client)
            count = self._continuity_refs.get(key, 0)
            if count > 1:
                self._continuity_refs[key] = count - 1
            else:
                self._continuity_refs.pop(key, None)
                for index, candidate in enumerate(self._retired_continuity):
                    if candidate is client:
                        retired = self._retired_continuity.pop(index)
                        break
        if retired is not None:
            self._close_continuity(retired)

    def _installation_identity(self) -> dict:
        return {
            "actor": self._actor, "connector_id": self.connector_id,
            "project": (self.default_scope or {}).get("space"),
        }

    def _refresh(self, expected) -> None:
        from jiuwen_memory_entry.local.client import ServiceClient
        from jiuwen_memory_entry.local.discovery import ServiceUnavailable, live_discovery

        discovery = live_discovery(self.home)
        if discovery is None or not _same_service(discovery, self.discovery):
            raise ServiceUnavailable("the original memory service has stopped")
        token_path = self.home.installs_dir / self.install_id / "token"
        token = token_path.read_text(encoding="utf-8").strip()
        if token != self.token:
            status = ServiceClient(discovery, token).status()
            if not self._service.matches_installation(
                status, self.install_id, self._installation_identity(),
            ):
                raise ServiceUnavailable("the original installation is unavailable")
        with self._lock:
            if self._closed:
                raise ServiceUnavailable("the memory bridge is closed")
            if (
                discovery.port == self.discovery.port
                and token == self.token
                and expected is self._continuity
            ):
                return
            if expected is not self._continuity and expected is not self._service:
                return
            self._replace_clients(discovery, token)

    def _refresh_auth(self, expected):
        # Serialize validation only. In-flight calls keep their client references.
        with self._rotation_lock:
            with self._lock:
                if self._closed:
                    return None
                if expected is not self._service:
                    return self._service if expected is self._rotated_from else None
            token = expected.rotated_token(
                self.home, self.install_id, self._installation_identity(),
            )
            with self._lock:
                if self._closed or not token or expected is not self._service:
                    return None
                self._replace_clients(self.discovery, token)
                self._rotated_from = expected
                return self._service

    def call(self, verb: str, payload: dict):
        with self._lock:
            client = self._acquire_continuity()
            service = self._service
        if client is None:
            return {"status": "unknown", "error": "transport_unavailable"}
        rejection = None
        try:
            result = client.call(
                verb, payload, raise_on_connect_error=True, raise_on_auth_error=True,
            )
        except _AuthenticationRejected as exc:
            rejection = exc.result
        except (httpx.ConnectError, httpx.ConnectTimeout):
            pass
        else:
            if not isinstance(result, dict) or "error" not in result:
                with self._lock:
                    if self._service is service:
                        self._lease_retry_after = 0.0
            return result
        finally:
            self._release_continuity(client)

        if rejection is not None:
            refreshed = self._refresh_auth(service)
            with self._lock:
                if refreshed is None or refreshed is not self._service:
                    return rejection
                client = self._acquire_continuity()
        else:
            try:
                self._refresh(client)
            except Exception:
                logger.warning("continuity connection refresh failed", exc_info=True)
                return {"status": "unknown", "error": "transport_unavailable"}

            client = self._acquire_continuity()
        if client is None:
            return {"status": "unknown", "error": "transport_unavailable"}
        try:
            return client.call(verb, payload)
        finally:
            self._release_continuity(client)

    def lease_service(self, client_id: str) -> None:
        from jiuwen_memory_entry.local.client import LeaseUnauthorized, is_connection_refused
        from jiuwen_memory_entry.local.discovery import ServiceUnavailable

        with self._lock:
            client = self._service
            rejected = time.monotonic() < self._lease_retry_after
        try:
            if rejected:
                # Check disk for rotation before sending another known-invalid credential.
                raise LeaseUnauthorized("lease failed: HTTP 401")
            client.lease(client_id)
            return
        except LeaseUnauthorized as rejection:
            with self._lock:
                if not rejected and client is self._service:
                    self._lease_retry_after = time.monotonic() + _REJECTED_LEASE_BACKOFF
            client = self._refresh_auth(client)
            with self._lock:
                if self._closed or client is None or client is not self._service:
                    raise rejection
        except (OSError, ServiceUnavailable) as exc:
            if not is_connection_refused(exc):
                raise
            self._refresh(client)
            with self._lock:
                client = self._service
        client.lease(client_id)

    def release_service(self, client_id: str) -> None:
        with self._lock:
            client = self._service
        client.release(client_id)

    def start(self) -> None:
        self.lease.start()

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.lease.close()
        with self._lock:
            client = self._continuity
            self._continuity = None
            clients = []
            if client is not None:
                if self._continuity_refs.get(id(client), 0):
                    self._retired_continuity.append(client)
                else:
                    clients.append(client)
            remaining = []
            for retired in self._retired_continuity:
                if self._continuity_refs.get(id(retired), 0):
                    remaining.append(retired)
                else:
                    clients.append(retired)
            self._retired_continuity = remaining
        for client in clients:
            self._close_continuity(client)


def _connect_wait_seconds() -> float:
    raw = os.environ.get(_CONNECT_WAIT_ENV, "").strip()
    if not raw:
        return _CONNECT_WAIT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logger.warning("ignoring invalid %s=%r", _CONNECT_WAIT_ENV, raw)
        return _CONNECT_WAIT_SECONDS
    if not math.isfinite(value):
        logger.warning("ignoring invalid %s=%r", _CONNECT_WAIT_ENV, raw)
        return _CONNECT_WAIT_SECONDS
    return max(0.0, value)


def _wait_for_discovery(home, live_discovery):
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable

    deadline = time.monotonic() + _connect_wait_seconds()
    last_error = None
    while True:
        try:
            discovery = live_discovery(home)
        except (OSError, ServiceUnavailable) as exc:
            discovery = None
            last_error = exc
        else:
            if discovery is not None:
                return discovery
            last_error = None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if isinstance(last_error, ServiceUnavailable):
                raise last_error
            raise ServiceUnavailable(
                "start the memory service before connecting the MCP bridge"
            ) from last_error
        time.sleep(min(_CONNECT_RETRY_SECONDS, remaining))


def _connect():
    if os.environ.get("AUTOSWARM_CALL_ID"):
        raise RuntimeError("AutoSwarm manages memory through its Hooks")
    http_url = os.environ.get("JIUWEN_MEMORY_HTTP_URL")
    if http_url:
        return _connect_portal(http_url)
    url = os.environ.get("AGENT_MEMORY_URL")
    install = os.environ.get("JIUWEN_MEMORY_INSTALL", "").strip()
    # The managed host config pins a local install; an inherited URL cannot redirect it.
    if url and not (install and os.environ.get("JIUWEN_MEMORY_HOME", "").strip()):
        return (
            ContinuityClient(url, os.environ["AGENT_MEMORY_API_KEY"]),
            "remote",
            None,
        )
    from jiuwen_memory_entry.local._swarm import _bridge_lock, _bridge_retired
    from jiuwen_memory_entry.local.discovery import ServiceUnavailable, live_discovery
    from jiuwen_memory_entry.local.home import resolve_home

    home = resolve_home()
    if not install:
        raise RuntimeError(
            "local MCP mode needs JIUWEN_MEMORY_INSTALL; run `jiuwen-memory connect` for "
            "this host first"
        )
    token_path = home.installs_dir / install / "token"
    if not token_path.exists():
        raise RuntimeError(f"unknown install {install!r}; run `jiuwen-memory connect` first")
    from jiuwen_memory_entry.local.install import install_default_scope

    default_scope = install_default_scope(home, install)
    if default_scope is None or not default_scope.space:
        raise RuntimeError(
            f"install record for {install!r} has no project; run `jiuwen-memory connect` "
            "again"
        )
    connector_id = ""
    hooks = False
    source_app = ""
    actor = {}
    try:
        record = json.loads(
            (home.installs_dir / install / "install.json").read_text(encoding="utf-8")
        )
        connector_id = str(record.get("connector_id", ""))
        actor = record.get("actor", {})
        host = record.get("host")
        if host == "autoswarm":
            raise RuntimeError("AutoSwarm installations do not support memory MCP")
        source_app = host if isinstance(host, str) else ""
        hooks = bool(record.get("hooks", str(record.get("host", "")) == "codex"))
    except (OSError, ValueError):
        connector_id = ""
        source_app = ""
    discovery = _wait_for_discovery(home, live_discovery)
    if _bridge_retired(home, _bridge_lock(discovery)):
        raise ServiceUnavailable("the packaged bridge has stopped with its Worker")
    token = token_path.read_text(encoding="utf-8").strip()
    local = _LocalConnection(
        discovery,
        home,
        token,
        install,
        connector_id,
        hooks,
        {"org": default_scope.org, "space": default_scope.space},
        source_app=source_app,
        actor=actor,
    )
    return local, "local", local


def _connect_portal(url: str):
    from jiuwen_memory_entry.local.home import MemoryHome

    target = urlsplit(url)
    host = target.hostname or ""
    try:
        loopback = ip_address(host).is_loopback
    except ValueError:
        loopback = False
    authority = f"[{host}]" if ":" in host else host
    local_origin = (
        target.scheme == "http" and target.port is not None
        and target.netloc == f"{authority}:{target.port}"
    )
    bridge_route = target.path == "/portal/agent-mcp" and not target.query and not target.fragment
    if not loopback or not local_origin or not bridge_route:
        raise ValueError("invalid HTTP Portal Agent endpoint")
    install = os.environ.get("JIUWEN_MEMORY_INSTALL", "")
    state = Path(os.environ.get("JIUWEN_MEMORY_HTTP_STATE", ""))
    if not install or Path(install).name != install or install in {".", ".."}:
        raise RuntimeError("the HTTP Portal installation is incomplete")
    if not state.is_absolute():
        raise RuntimeError("the HTTP Portal installation directory is missing")
    token_path = MemoryHome(state).installs_dir / install / "token"
    token = token_path.read_text(encoding="utf-8").strip()
    client = PortalAgentClient(url, token, trust_env=False)
    try:
        client.verify()
    except BaseException:
        client.close()
        raise
    return client, "portal_http", None


def schemas_for(
    mode: str, *, hooks: bool = False, local_scope: dict | None = None
) -> list[dict]:
    """Return model-facing tools for Local, managed HTTP Portal, or remote MCP."""
    if mode == "portal_http":
        return _core_tool_schemas()
    if mode == "local":
        if not local_scope:
            raise ValueError("local MCP mode has no installation scope")
        return _core_tool_schemas()
    return tool_schemas(hooks=hooks)


def _core_tool_schemas() -> list[dict]:
    def text(description):
        return {"type": "string", "minLength": 1, "description": description}

    def schema(name, description, properties, required):
        return {
            "name": name,
            "description": description + " Scope is managed automatically.",
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        }

    def tool_fields(name):
        required, optional = _LOCAL_TOOL_FIELDS[name]
        return {field: properties[field] for field in (*required, *optional)}, list(required)

    search_top_k = {
        "type": "integer",
        "minimum": 1,
        "default": 10,
        "description": "Maximum number of results; defaults to 10.",
    }
    task_top_k = {
        **search_top_k,
        "maximum": 100,
        "default": 5,
        "description": "Maximum number of results; defaults to 5.",
    }
    request_properties = {
        "operation": {
            "type": "string",
            "enum": ["find", "get", "create", "bind", "unbind", "close"],
            "description": "find, get, create, bind, unbind, or close one task.",
        },
        "request_id": text(
            "Stable idempotency key for create, bind, unbind, or close; reuse it for recovery."
        ),
        "task_id": text("Known task ID or exact find result."),
        "expected_revision": {
            "type": "integer",
            "minimum": 0,
            "description": "Current revision for bind, unbind, or close; never guess it.",
        },
        "context_id": text("Real host context ID for bind or find, not a task ID."),
        "binding_id": text("Your own binding ID from task output."),
        "title": text("Task title for create."),
        "description": text("Task description for create."),
        "reason": text("Reason for unbind or close; required for close."),
        "query": text("Find by task description; required unless context_id is supplied."),
        "top_k": task_top_k,
        "parent_task_id": {
            "anyOf": [{"type": "string"}, {"type": "null"}],
            "description": "Optional parent task for create; omit or use null for a root task.",
        },
    }
    operation_specs = []
    for operation, (required, optional) in _TASK_OPERATION_FIELDS.items():
        allowed = {"operation", *required, *optional}
        then = {
            "required": list(required),
            "properties": {
                field: False for field in request_properties if field not in allowed
            },
        }
        if operation == "find":
            then["anyOf"] = [
                {"required": ["query"]},
                {"required": ["context_id"]},
            ]
        operation_specs.append({
            "if": {
                "properties": {"operation": {"const": operation}},
                "required": ["operation"],
            },
            "then": then,
        })
    properties = {
        "content": text("Self-contained memory content."),
        "query": text("Memory search query."),
        "top_k": search_top_k,
        "task_id": text("Confirmed task ID."),
        "binding_id": text("Your active binding ID for this task."),
        "event_id": text("Stable idempotency key for this task event."),
        "duty": {
            "anyOf": [
                {"type": "string"},
                {"type": "array", "items": {"type": "string"}},
            ],
            "description": "Optional retrieval duty or list of duties from the registered policy.",
        },
    }
    memory_add, memory_add_required = tool_fields("memory_add")
    memory_search, memory_search_required = tool_fields("memory_search")
    task_add, task_add_required = tool_fields("task_add")
    task_search, task_search_required = tool_fields("task_search")
    specs = [
        schema(
            "memory_add",
            "Save durable cross-task information such as preferences, stable facts, or "
            "reusable experience.",
            memory_add,
            memory_add_required,
        ),
        schema(
            "memory_search",
            "Search general memory by meaning. Use task_search for a known task's background.",
            memory_search,
            memory_search_required,
        ),
        schema(
            "task_add",
            "Record progress, decisions, blockers, or results for an already bound task. "
            "Repeat an identical request to reconcile an unknown result. "
            "A task write never falls back to ordinary memory.",
            task_add,
            task_add_required,
        ),
        schema(
            "task_search",
            "Search memory in the context of an already known task. Results can include other "
            "readable memory; this is not a task-only filter.",
            task_search,
            task_search_required,
        ),
        schema(
            "task_manage",
            "Find, read, create, bind, unbind, or close tasks. The installation is selected "
            "automatically. Copy task and binding IDs and revisions from tool results.",
            {"request": {
                "type": "object",
                "properties": request_properties,
                "required": ["operation"],
                "additionalProperties": False,
                "allOf": operation_specs,
            }},
            ["request"],
        ),
    ]
    return specs


def _rejection_result(types, name: str, result: dict):
    error = str(result.get("error") or "rejected")
    task_tool = name in {"task_add", "task_search", "task_manage"}
    if task_tool and error == "task_lookup_failed":
        action = (
            "Task binding lookup did not complete. Retry the original operation "
            "with its original event ID after lookup recovers."
        )
    elif error.startswith("http_401"):
        action = "This installation is not authorized; reconnect it before retrying."
    elif error.startswith("http_429"):
        action = "The memory service is rate limiting requests; wait before retrying."
    elif task_tool and (error == "invalid_binding" or error.startswith("http_403")):
        action = "Read the task and your active binding with task_manage get, then retry."
    elif task_tool and error.startswith("http_409"):
        action = "Read the task state with task_manage get before retrying this operation."
    elif error.startswith("http_403"):
        action = "Check this installation's memory access, then retry."
    elif error.startswith("http_400") or error == "invalid_arguments":
        request_kind = "task" if task_tool else "memory"
        action = f"Correct the {request_kind} request fields, then retry."
    elif task_tool:
        action = "Check the task and current binding, then correct the request if needed."
    else:
        action = "Check the memory request and service access, then retry if needed."
    content = {
        "status": "rejected",
        "error": error,
        "next_action": action,
    }
    return types.CallToolResult(
        isError=True,
        content=[
            types.TextContent(type="text", text=json.dumps(content, ensure_ascii=False))
        ],
    )


def _same_service(current, original):
    return (current.pid, current.instance_nonce, current.home) == (
        original.pid, original.instance_nonce, original.home,
    )


def _watch_service(local, stopped: threading.Event) -> None:
    """Only run in the dedicated Local stdio process. Its host may keep stdin open."""
    from jiuwen_memory_entry.local._swarm import (
        _bridge_lock,
        _bridge_retired,
        _held,
        _owner,
        _worker_alive,
    )
    from jiuwen_memory_entry.local.discovery import probe, read_discovery

    home, original = local.home, local.discovery
    generation = None
    bridge = _bridge_lock(original)
    misses = 0
    while not stopped.wait(0.5):
        try:
            if generation is None:
                generation = _owner(home)
            current = read_discovery(home)
            if current and not _same_service(current, original):
                break
            if generation and not _worker_alive(home, generation):
                break
            if _bridge_retired(home, bridge):
                break
            # A reload preserves the instance and the server lock. A crashed
            # process may leave a stale discovery file but cannot retain its lock.
            if current and (_held(home, "local-server.lock") or probe(current)):
                misses = 0
                continue
        except (OSError, ValueError):
            logger.debug("cannot read Local service identity, counting a missed check")
        misses += 1
        if misses >= 3:
            break
    if not stopped.is_set():
        # The stdio reader can be blocked indefinitely on the host's pipe.
        # This process owns no stores. It must never terminate the parent Agent.
        _exit(0)


def _create_server(client, mode, local):
    import mcp.types as types
    from mcp.server.lowlevel import Server

    schemas = schemas_for(
        mode,
        hooks=bool(getattr(local, "hooks", False)) if local is not None else False,
        local_scope=getattr(local, "default_scope", None) if local is not None else None,
    )
    by_name = {schema["name"]: schema for schema in schemas}

    server = Server("agent-memory-continuity")

    @server.list_tools()
    async def list_tools():
        return [
            types.Tool(
                name=schema["name"],
                description=schema["description"],
                inputSchema=schema["parameters"],
            )
            for schema in schemas
        ]

    @server.call_tool(validate_input=True)
    async def call_tool(name, arguments):
        if name not in by_name:
            raise ValueError(f"unknown tool: {name}")
        result = await _dispatch_tool(name, arguments, client, mode, local)
        is_agent_result = mode in {"local", "portal_http"} and name in _RESULT_TOOLS
        if is_agent_result and isinstance(result, dict) and result.get("status") == "rejected":
            return _rejection_result(types, name, result)
        return [types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]

    return server


async def run():
    from mcp.server.stdio import stdio_server

    client, mode, local = _connect()
    stopped = threading.Event()
    try:
        if local is not None:
            local.start()
            if __name__ == "__main__" and mode == "local":
                threading.Thread(
                    target=_watch_service, args=(local, stopped), daemon=True,
                    name="memory-service-watch",
                ).start()
        server = _create_server(client, mode, local)
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())
    finally:
        stopped.set()
        client.close()


async def _dispatch_tool(name, arguments, client, mode: str, local):
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise ValueError(f"invalid_arguments: {name}: arguments must be an object")
    if mode in {"local", "portal_http"}:
        verb, payload = _core_tool_call(name, arguments)
        if mode == "local":
            payload = _apply_local_scope(
                verb, payload, local.default_scope, local_source=local.source_app,
            )
        if mode == "local" and (verb == "continuity_task" or name == "task_add"):
            await _check_task_operation(client, local, payload)
    else:
        verb = name.removeprefix("agent_memory_")
        payload = arguments
    return await asyncio.to_thread(client.call, verb, payload)


def _local_tool_call(
    name: str, arguments: dict, local_scope: dict | None, *, local_source: str = "",
) -> tuple[str, dict]:
    """Validate a model-facing Local tool and map it to the service verb."""
    verb, payload = _core_tool_call(name, arguments)
    return verb, _apply_local_scope(
        verb, payload, local_scope, local_source=local_source,
    )


def _core_tool_call(name: str, arguments: dict) -> tuple[str, dict]:
    """Validate one core tool and translate it to an existing service operation."""
    if name not in _CORE_TOOL_ROUTES:
        raise ValueError(f"unknown tool: {name}")
    if not isinstance(arguments, dict):
        raise ValueError(f"invalid_arguments: {name}: arguments must be an object")
    args = dict(arguments)
    verb = _CORE_TOOL_ROUTES[name]

    if name == "memory_add":
        _check_tool_fields(name, args)
        payload = {"content": args["content"]}
    elif name == "memory_search":
        _check_tool_fields(name, args)
        payload = {"query": args["query"]}
        top_k = _validated_top_k(name, args)
        if top_k is not None:
            payload["top_k"] = top_k
    elif name == "task_add":
        _check_tool_fields(name, args)
        payload = {
            "content": args["content"],
            "continuity": {
                "task_id": args["task_id"],
                "binding_id": args["binding_id"],
                "event_id": args["event_id"],
            },
        }
    elif name == "task_search":
        _check_tool_fields(name, args)
        payload = {"task_id": args["task_id"], "query": args["query"]}
        top_k = _validated_top_k(name, args)
        if top_k is not None:
            payload["top_k"] = top_k
        if "duty" in args:
            payload["duty"] = _validated_duty(name, args["duty"])
    elif name == "task_manage":
        _check_fields(name, args, {"request"})
        if not isinstance(args.get("request"), dict):
            _invalid(name, "requires an object field 'request'")
        payload = {"request": _task_manage_request(args["request"])}
    return verb, payload


def _check_tool_fields(name: str, values: dict) -> None:
    required, optional = _LOCAL_TOOL_FIELDS[name]
    _check_fields(name, values, set(required).union(optional))
    hints = {
        ("task_add", "task_id"): (
            "; call task_manage with operation='get' to obtain the confirmed task_id "
            "and your active binding_id, then retry"
        ),
        ("task_add", "binding_id"): (
            "; call task_manage with operation='get' to obtain the confirmed task_id "
            "and your active binding_id, then retry"
        ),
        ("task_add", "event_id"): (
            "; use a stable ID so an unknown result can be recovered safely"
        ),
        ("task_search", "task_id"): (
            "; call task_manage with operation='find' or 'get' first"
        ),
    }
    for field in required:
        _required_text(name, values, field, hint=hints.get((name, field), ""))


def _check_fields(name: str, values: dict, allowed: set[str]) -> None:
    unknown = sorted(set(values) - allowed)
    if unknown:
        _invalid(name, "does not accept field(s): " + ", ".join(unknown))


def _required_text(name: str, values: dict, field: str, *, hint: str = "") -> str:
    if field not in values:
        _invalid(name, f"missing required non-empty string '{field}'{hint}")
    return _non_empty_text(name, field, values[field], hint=hint)


def _optional_text(name: str, values: dict, field: str) -> str | None:
    if field not in values:
        return None
    return _non_empty_text(name, field, values[field])


def _non_empty_text(name: str, field: str, value, *, hint: str = "") -> str:
    if not isinstance(value, str) or not value.strip():
        _invalid(name, f"'{field}' must be a non-empty string{hint}")
    return value


def _validated_top_k(
    name: str, values: dict, *, maximum: int | None = None,
) -> int | None:
    if "top_k" not in values:
        return None
    value = values.get("top_k")
    if type(value) is not int or value < 1:
        _invalid(name, "'top_k' must be a positive integer")
    if maximum is not None and value > maximum:
        _invalid(name, f"'top_k' must be between 1 and {maximum}")
    return value


def _validated_duty(name: str, value):
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return value
    _invalid(name, "'duty' must be a string or an array of strings")


def _task_manage_request(values: dict) -> dict:
    name = "task_manage"
    operation = _required_text(name, values, "operation")
    fields = _TASK_OPERATION_FIELDS.get(operation)
    if fields is None:
        _invalid(
            name,
            f"operation '{operation}' is unavailable; "
            "use find, get, create, bind, unbind, or close",
        )
    required, optional = fields
    _check_fields(name, values, {"operation", *required, *optional})
    request = {"operation": operation}
    for field in required:
        if field == "expected_revision":
            revision = values.get(field)
            if type(revision) is not int or revision < 0:
                _invalid(name, "'expected_revision' must be a non-negative integer")
            request[field] = revision
        else:
            request[field] = _required_text(name, values, field)
    for field in optional:
        if field == "top_k":
            top_k = _validated_top_k(name, values, maximum=100)
            if top_k is not None:
                request[field] = top_k
        elif field == "parent_task_id":
            if field in values:
                parent_task_id = values[field]
                if parent_task_id is not None and not isinstance(parent_task_id, str):
                    _invalid(name, "'parent_task_id' must be a string or null")
                request[field] = parent_task_id
        elif field in values:
            request[field] = _optional_text(name, values, field)
    if operation == "find" and not (request.get("query") or request.get("context_id")):
        _invalid(name, "find requires 'query' or 'context_id'")
    return request


def _invalid(name: str, message: str) -> NoReturn:
    raise ValueError(f"invalid_arguments: {name}: {message}")


def _apply_local_scope(
    verb: str, arguments: dict, local_scope: dict | None, *, local_source: str = "",
) -> dict:
    """Reject caller-supplied Scope and inject the fixed installation project."""
    if not local_scope:
        raise ValueError("local MCP mode has no installation scope")
    payload = dict(arguments)
    if verb == "search":
        if "context" in payload:
            raise ValueError("context is managed automatically in local MCP mode")
        payload["context"] = {"scope": dict(local_scope)}
        return payload
    if verb in {"add", "continuity_task"}:
        if "scope" in payload:
            raise ValueError("scope is managed automatically in local MCP mode")
        payload["scope"] = dict(local_scope)
    if verb == "add" and local_source:
        metadata = payload.get("system_metadata")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("system_metadata must be an object")
        explicit = (metadata or {}).get("source_app")
        if explicit and explicit != local_source:
            raise ValueError("source_app is managed automatically in local MCP mode")
        payload["system_metadata"] = {**(metadata or {}), "source_app": local_source}
    return payload


def _binding_is_active(item: object, *, binding_id: str, connector_id: str) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("binding_id") != binding_id:
        return False
    if item.get("connector_id") != connector_id:
        return False
    return item.get("active") is True


def _task_bindings(view: object) -> list | None:
    if not isinstance(view, dict):
        return None
    bindings = view.get("bindings")
    return bindings if isinstance(bindings, list) else None


async def _check_task_operation(client, local, arguments: dict) -> None:
    """Require an owned binding for task completion; retain other management limits."""
    continuity = arguments.get("continuity")
    own = getattr(local, "connector_id", "")
    if isinstance(continuity, dict):
        binding_id = str(continuity.get("binding_id", ""))
        task_id = str(continuity.get("task_id", ""))
        view = await asyncio.to_thread(
            client.call,
            "continuity_task",
            {
                "scope": arguments.get("scope") or {},
                "request": {"operation": "get", "task_id": task_id},
            },
        )
        bindings = _task_bindings(view)
        if bindings is None:
            error = view.get("error") if isinstance(view, dict) else None
            detail = f" ({error})" if isinstance(error, str) and error else ""
            raise ValueError(
                f"task_lookup_failed{detail}: task event was not submitted; retry after "
                "the binding lookup recovers with the same event_id"
            )
        owned = [
            item for item in bindings
            if _binding_is_active(item, binding_id=binding_id, connector_id=own)
        ]
        if not own or not owned:
            raise ValueError(
                "invalid_binding: task_add requires your own active binding_id "
                "from task_manage get"
            )
        return
    request = arguments.get("request") if isinstance(arguments.get("request"), dict) else {}
    operation = str(request.get("operation", ""))
    if operation in _ADMIN_OPERATIONS or (
        operation in {"unbind", "close"} and not request.get("binding_id")
    ):
        raise ValueError(
            f"invalid_arguments: task_manage: operation {operation!r} is not available; "
            "attach is unavailable, and unbind/close require your own active binding_id"
        )
    if operation == "close":
        for field in ("background", "title", "description", "parent_task_id"):
            if request.get(field):
                raise ValueError(
                    "invalid_arguments: task_manage close cannot change task metadata "
                    "or background"
                )
    if operation in {"unbind", "close"}:
        scope = arguments.get("scope") or {}
        view = await asyncio.to_thread(
            client.call,
            "continuity_task",
            {"scope": scope,
             "request": {"operation": "get", "task_id": request.get("task_id", "")}},
        )
        bindings = _task_bindings(view)
        if bindings is None:
            raise ValueError(
                "task_lookup_failed: task lookup failed; cannot verify this binding; "
                "call task_manage with operation='get' and retry with your active binding_id"
            )
        connectors = {
            str(item.get("binding_id")): str(item.get("connector_id"))
            for item in (bindings or [])
            if isinstance(item, dict)
        }
        if not own or connectors.get(str(request.get("binding_id", ""))) != own:
            raise ValueError(
                f"invalid_binding: task_manage {operation} requires your own binding_id "
                "from task_manage get"
            )
        if operation == "close" and not any(
            isinstance(item, dict)
            and item.get("binding_id") == request.get("binding_id")
            and item.get("connector_id") == own
            and item.get("active") is True
            for item in bindings
        ):
            raise ValueError(
                "invalid_binding: task_manage close requires your own active binding_id "
                "from task_manage get"
            )


if __name__ == "__main__":
    asyncio.run(run())
