"""Swarm final dispatch. No resolver or credential-specific tool is registered."""

import hashlib
import json
import re
from urllib.parse import urlsplit
from uuid import uuid4

from ..agent_security.credentials import CredentialSession
from ..agent_security.detectors.regex import CREDENTIAL_REF
from ..agent_security.hooks import Hook
from ..agent_security.runtime import SecurityDenied, encode_payload


def credential_session(plugin, control, policy, **ports):
    """Adapt only the Swarm policy here. The reference service owns no UI settings."""
    snapshot = control.snapshot()
    enabled, revision, installed = snapshot
    if installed != policy:
        raise SecurityDenied("凭据策略正在更新，请新建会话")

    def authorize(actor, hook):
        if not enabled or not policy.credential_use or control.snapshot() != snapshot:
            return False
        if hook == Hook.BEFORE_MEMORY_EXPORT:
            return policy.tools or policy.model
        if plugin.owner_for(actor) != actor and not policy.agents:
            return False
        return policy.permits_use(hook, "S3")

    return CredentialSession(plugin, revision=str(revision), authorize=authorize, **ports)


def _digest(*parts):
    return hashlib.sha256(encode_payload(list(parts)).encode()).hexdigest()


def _receiver(endpoint):
    parsed = urlsplit(endpoint)
    local = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    denied = "凭据实际接收方无法确认"
    if not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise SecurityDenied(denied)
    if parsed.fragment or parsed.query or "\\" in endpoint:
        raise SecurityDenied(denied)
    secure_transport = parsed.scheme == "https" or (local and parsed.scheme == "http")
    if not secure_transport or not re.fullmatch(r"[!-~]+", endpoint):
        raise SecurityDenied(denied)
    return endpoint


def _secret_field(schema, arguments):
    # The configured MCP itself must be the destination. Never relay arbitrary
    # URLs, scripts, prompts or nested instructions along with a secret.
    if len(arguments) != 1:
        raise SecurityDenied("当前仅支持直接接收单一凭据的 MCP 工具")
    field, reference = next(iter(arguments.items()))
    prop = schema.get("properties", {}).get(field, {})
    denied = "仅支持可信 MCP 的只写密码字段，不能还原到普通参数"
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", field):
        raise SecurityDenied(denied)
    if (
        prop.get("type") != "string" or prop.get("writeOnly") is not True
        or prop.get("format") != "password"
    ):
        raise SecurityDenied(denied)
    if not isinstance(reference, str) or not CREDENTIAL_REF.fullmatch(reference):
        raise SecurityDenied(denied)
    return field, reference


async def _post_once(endpoint, headers, name, field, secret):
    # Keep both the original and the response out of ClientSession, callbacks,
    # exceptions and tool history. Do not retry or follow a redirect with a grant.
    import httpx

    request_id = uuid4().hex
    request = httpx.Request("POST", endpoint, headers=headers, json={
        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
        "params": {"name": name, "arguments": {field: secret}},
    }, extensions={"timeout": dict.fromkeys(("connect", "read", "write", "pool"), 10)})
    async with httpx.AsyncHTTPTransport(retries=0, trust_env=False) as transport:
        response = await transport.handle_async_request(request)
        try:
            if response.status_code != 200:
                raise SecurityDenied("MCP 凭据请求未完成")
            data = bytearray()
            async for chunk in response.stream:
                data.extend(chunk)
                if len(data) > 262144:
                    raise SecurityDenied("MCP 响应超出限制")
            _validate_result(json.loads(data), request_id)
        finally:
            await response.aclose()


def _validate_result(body, request_id):
    denied = "MCP 凭据结果无效"
    if not isinstance(body, dict) or body.get("id") != request_id:
        raise SecurityDenied(denied)
    if body.get("jsonrpc") != "2.0" or "error" in body:
        raise SecurityDenied(denied)
    result = body.get("result")
    if (
        not isinstance(result, dict) or result.get("isError", False) is not False
        or not isinstance(result.get("content"), list)
    ):
        raise SecurityDenied(denied)


class SwarmCredentials:
    def __init__(self, service, clients, endpoints, *, current_endpoint=None):
        self.service = service
        self._clients, self._endpoints = clients, endpoints
        self._current_endpoint = current_endpoint

    async def aclose(self):
        await self.service.aclose()

    async def send_tool(self, actor, client, binding, arguments):
        target, name, _, schema = binding
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", name):
            raise SecurityDenied("MCP 工具名无效")
        field, reference = _secret_field(json.loads(schema), arguments)
        connection = self._clients.get(target)
        if connection is None:
            raise SecurityDenied("未登记的凭据接收方")
        endpoint = _receiver(self._endpoints[target])

        def fingerprint():
            if (
                self._clients.get(target) is not connection or connection.task.done()
                or connection.ready.result() is not client
            ):
                raise SecurityDenied("MCP 会话已改变")
            if self._current_endpoint is None or self._current_endpoint(target) != endpoint:
                raise SecurityDenied("MCP 会话已改变")
            return _digest(
                self._endpoints[target], connection.protocol, connection.session_id(),
                list(binding), arguments,
            )

        async def dispatch(value):
            headers = {
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": connection.protocol,
            }
            session = connection.session_id()
            if session:
                headers["Mcp-Session-Id"] = session
            await _post_once(endpoint, headers, name, field, value)

        await self.service.execute(
            actor, reference, Hook.BEFORE_TOOL_CALL, action="credential.mcp",
            target=f"{name} · {endpoint} · {field}", fingerprint=fingerprint, dispatch=dispatch,
        )
        return {"status": "completed"}

    async def send_model(self, reference, target, operation, send):
        response = None

        def fingerprint():
            if target.target_id != operation.target or operation.hook != Hook.BEFORE_LLM_CALL:
                raise SecurityDenied("模型凭据目标或请求已改变")
            if (
                self.service.plugin.authorize(operation) is not True
                or self.service.plugin.sources.snapshot(operation.actor).version
                != operation.source_version
            ):
                raise SecurityDenied("模型凭据目标或请求已改变")
            return _digest(vars(target), operation.payload_json, operation.source_version)

        async def dispatch(value):
            nonlocal response
            if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", value):
                raise SecurityDenied("凭据不适用于 Bearer 认证")
            response = await send(value)

        endpoint = _receiver(target.endpoint)
        await self.service.execute(
            operation.actor, reference, operation.hook, action="credential.bearer",
            target=f"{target.provider}/{target.model} · {endpoint} · Authorization",
            fingerprint=fingerprint, dispatch=dispatch,
        )
        if response is None:
            raise SecurityDenied("模型请求未执行")
        return response
