"""MCP bridge: remote service when configured, local service otherwise (F17 D10).

Remote mode keeps the existing behaviour (``AGENT_MEMORY_URL`` + ``AGENT_MEMORY_API_KEY``).
Local mode discovers an already running service, authenticates
with the install token named by ``JIUWEN_MEMORY_INSTALL`` and keeps a lease alive so the
service stays up while this host runs. Agents may close tasks through their own
active bindings; cross-connector binding management and attach remain unavailable.
"""

import asyncio
import hashlib
import json
import logging
import math
import os
import threading
import time
from collections import deque
from ipaddress import ip_address
from os import _exit
from pathlib import Path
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
        self.experience_scope = dict(default_scope or {})
        if actor and actor.get("org") == self.experience_scope.get("org"):
            self.experience_scope.update({
                axis: actor[axis] for axis in ("agent", "user") if actor.get(axis)
            })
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


def _experience_search_schema():
    return {
        "name": "agent_memory_experience",
        "description": "Search reusable lessons from completed tasks in this memory space.",
        "parameters": {
            "type": "object", "additionalProperties": False, "required": ["query"],
            "properties": {"query": {"type": "string", "minLength": 1}},
        },
    }


def _experience_schema():
    return {
        "name": "agent_memory_submit_experience",
        "description": (
            "Submit a completed task with real tool results to extract reusable experience. "
            "For command checks, pass the original JSON arguments as input and the native "
            "result including its exit status. Never infer a missing exit code. "
            "For this task's agent_memory_experience results, copy each unit_id to retrieved[].id "
            "and system_metadata.usage_ref to retrieved[].ref. Omit retrieved if none. "
            "Omit secrets, private data and reasoning. Never invent steps."
        ),
        "parameters": {
            "type": "object", "additionalProperties": False,
            "required": ["prompt", "answer", "steps"],
            "properties": {
                "prompt": {"type": "string", "maxLength": 4096},
                "answer": {"type": "string", "maxLength": 4096},
                "retrieved": {"type": "array", "maxItems": 64, "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["id", "ref"],
                    "properties": {
                        "id": {"type": "string", "minLength": 1, "maxLength": 128},
                        "ref": {"type": "string", "pattern": r"^[0-9]{1,8}\.[en]$"},
                    },
                }},
                "steps": {"type": "array", "minItems": 1, "maxItems": 64, "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["tool", "result"],
                    "properties": {
                        "tool": {"type": "string", "maxLength": 100},
                        "input": {"type": "string", "maxLength": 4096},
                        "result": {"type": "string", "maxLength": 4096},
                        "error": {"type": "boolean"},
                    },
                }},
            },
        },
    }


def schemas_for(
    mode: str, *, hooks: bool = False, local_scope: dict | None = None
) -> list[dict]:
    """Expose only personal memory I/O for managed HTTP Portal installations."""
    if mode == "portal_http":
        return [
            _experience_schema(),
            _experience_search_schema(),
            {"name": "agent_memory_add", "description": "Write a memory to this Portal instance.",
             "parameters": {"type": "object", "properties": {"content": {"type": "string"}},
                            "required": ["content"], "additionalProperties": False}},
            {"name": "agent_memory_search",
             "description": "Search this Portal instance's memories.",
             "parameters": {"type": "object", "properties": {"query": {"type": "string"}},
                            "required": ["query"], "additionalProperties": False}},
        ]
    schemas = tool_schemas(
        include_io=(mode == "local"),
        hooks=hooks,
        local_default_scope=local_scope if mode == "local" else None,
    )
    if mode == "local":
        schemas.extend((_experience_schema(), _experience_search_schema()))
    return schemas


class _ExperienceReferences:
    """Remember only reference pairs returned by this bridge, never lesson text."""

    def __init__(self) -> None:
        self._recent: deque[tuple[str, str]] = deque(maxlen=256)

    def record(self, result: dict) -> None:
        for item in result.get("items") or []:
            metadata = item.get("system_metadata") or {}
            entry_id, ref = item.get("unit_id"), metadata.get("usage_ref")
            if isinstance(entry_id, str) and isinstance(ref, str):
                self._recent.append((entry_id, ref))

    def check(self, raw: object) -> None:
        from jiuwen_memory_entry.local.trajectory import experience_references

        for item in experience_references(raw):
            if (item["id"], item["ref"]) not in self._recent:
                raise ValueError("retrieve the experience through this MCP connection first")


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
    experience_refs = _ExperienceReferences()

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
        verb = name.removeprefix("agent_memory_")
        arguments = arguments or {}
        if verb == "submit_experience" and "retrieved" in arguments:
            experience_refs.check(arguments["retrieved"])
        if verb == "experience":
            if set(arguments) != {"query"} or not isinstance(arguments["query"], str):
                raise ValueError("experience search requires a query")
            verb = "search"
            if mode == "portal_http":
                arguments = {**arguments, "memory_type": "experience"}
        if mode == "local":
            scope = local.default_scope
            if verb == "submit_experience":
                scope = local.experience_scope
                verb = "add"
            arguments = _apply_local_scope(name, arguments, scope, local_source=local.source_app)
        if mode == "local" and verb == "continuity_task":
            await _check_task_operation(client, local, arguments)
        result = await asyncio.to_thread(client.call, verb, arguments)
        if name == "agent_memory_experience":
            experience_refs.record(result)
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


def _apply_local_scope(
    name: str, arguments: dict, local_scope: dict | None, *, local_source: str = "",
) -> dict:
    """Reject caller-supplied Scope and inject the fixed installation project."""
    if not local_scope:
        raise ValueError("local MCP mode has no installation scope")
    if name == "agent_memory_submit_experience":
        from jiuwen_memory_entry.local.trajectory import experience_write

        if not (local_scope.get("agent") or local_scope.get("user")):
            raise ValueError("experience submission requires an installation identity")
        write = experience_write(local_source, arguments)
        # Local verifies the complete wire content before deriving the stable evidence id.
        if arguments.get("retrieved"):
            write["system_metadata"]["trajectory_id"] = hashlib.sha256(
                write["content"].encode()
            ).hexdigest()
        return {**write, "scope": dict(local_scope)}
    payload = dict(arguments)
    if name == "agent_memory_experience":
        from jiuwen_memory_entry.core.profiles import AGENT_EXPERIENCE_TOP_K

        return {
            "query": arguments["query"],
            "context": {"scope": dict(local_scope), "extensions": {"memory_type": "experience"}},
            "filters": {"system_metadata.memory_type": "experience",
                        "system_metadata.is_credential": {"ne": "true"}},
            "disclosure": "l2", "top_k": AGENT_EXPERIENCE_TOP_K,
        }
    if name == "agent_memory_search":
        if "context" in payload:
            raise ValueError("context is managed automatically in local MCP mode")
        payload["context"] = {"scope": dict(local_scope)}
    if name in _SCOPE_TOOLS:
        if "scope" in payload:
            raise ValueError("scope is managed automatically in local MCP mode")
        payload["scope"] = dict(local_scope)
    if name == "agent_memory_add" and local_source:
        metadata = payload.get("system_metadata")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError("system_metadata must be an object")
        explicit = (metadata or {}).get("source_app")
        if explicit and explicit != local_source:
            raise ValueError("source_app is managed automatically in local MCP mode")
        payload["system_metadata"] = {**(metadata or {}), "source_app": local_source}
    return payload


async def _check_task_operation(client, local, arguments: dict) -> None:
    """Require an owned binding for task completion; retain other management limits."""
    request = arguments.get("request") if isinstance(arguments.get("request"), dict) else {}
    operation = str(request.get("operation", ""))
    if operation in _ADMIN_OPERATIONS or (
        operation in {"unbind", "close"} and not request.get("binding_id")
    ):
        raise ValueError(
            f"operation {operation!r} is not available to agent surfaces; "
            "attach is unavailable and unbind/close require your own binding_id"
        )
    own = getattr(local, "connector_id", "")
    if operation == "bind":
        if not own or request.get("connector_id") != own:
            raise ValueError("agents may only bind their own connection")
        return
    if operation == "close":
        for field in ("background", "title", "description", "parent_task_id"):
            if request.get(field):
                raise ValueError("task completion cannot change task metadata or background")
    if operation in {"unbind", "close"}:
        scope = arguments.get("scope") or {}
        view = await asyncio.to_thread(
            client.call,
            "continuity_task",
            {"scope": scope,
             "request": {"operation": "get", "task_id": request.get("task_id", "")}},
        )
        if not isinstance(view, dict) or not isinstance(view.get("bindings"), list):
            raise ValueError(
                "task lookup failed; cannot verify which connection owns this binding"
            )
        bindings = view["bindings"]
        connectors = {
            str(item.get("binding_id")): str(item.get("connector_id"))
            for item in (bindings or [])
            if isinstance(item, dict)
        }
        if not own or connectors.get(str(request.get("binding_id", ""))) != own:
            raise ValueError(f"agents may only {operation} through their own connection")
        if operation == "close" and not any(
            isinstance(item, dict)
            and item.get("binding_id") == request.get("binding_id")
            and item.get("connector_id") == own
            and item.get("active") is True
            for item in bindings
        ):
            raise ValueError("task completion requires your own active binding")


if __name__ == "__main__":
    asyncio.run(run())
