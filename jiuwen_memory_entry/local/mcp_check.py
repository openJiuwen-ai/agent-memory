# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Check the managed stdio bridge using the same launch settings as the host."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path

from jiuwen_memory_entry.core.error_response import read_process_stderr
from jiuwen_memory_entry.local.hosts import HostInstall

logger = logging.getLogger(__name__)
CHECK_TIMEOUT = 30
VERIFIED = "verified"
CHECK_ERRORS = {
    "mcp_missing": "The client Python environment is missing the mcp package.",
    "mcp_verifier_missing": "The local installer is missing the mcp package.",
    "mcp_start_failed": "The configured Python interpreter could not start the memory bridge.",
    "mcp_service_failed": "Start the local memory service before verifying the connection.",
    "mcp_timeout": "The memory bridge timed out during verification.",
    "mcp_handshake_failed": "The memory bridge could not initialize or list its memory tools.",
    "mcp_config_changed": "The client's current configuration does not match this installation.",
}


class BridgeCheckError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(CHECK_ERRORS[code])


def _has_error(error: Exception, kind: type[Exception]) -> bool:
    if isinstance(error, ExceptionGroup):
        return error.subgroup(kind) is not None
    return isinstance(error, kind)


def expected_contract(install: HostInstall) -> dict[str, dict]:
    from jiuwen_memory_adapter.continuity.mcp import schemas_for

    schemas = (
        schemas_for("portal_http")
        if install.http_url
        else schemas_for("local", local_scope={"org": "", "space": ""})
    )
    return {schema["name"]: schema["parameters"] for schema in schemas}


def expected_contract_digest(install: HostInstall) -> str:
    """Hash the current model-visible tool names and input schemas for one mode."""
    return _contract_digest(expected_contract(install))


def _contract_digest(contract: dict[str, dict]) -> str:
    encoded = json.dumps(
        contract, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def check_bridge(install: HostInstall, directory: Path) -> str:
    """Verify the configured bridge and return its model-visible contract digest."""
    # Keep status and scan usable when upgrading an existing environment without the SDK.
    try:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
    except ImportError as exc:
        raise BridgeCheckError("mcp_verifier_missing") from exc

    # The SDK inherits the platform's basic host environment, without the Portal's
    # development PYTHONPATH or remote memory credentials. Use a neutral working directory.
    launch = install.mcp_server()
    inherited_home = os.environ.get("JIUWEN_MEMORY_HOME")
    if inherited_home and not install.http_url:
        # Older clients may inherit this setting from their launcher.
        launch["env"].setdefault("JIUWEN_MEMORY_HOME", inherited_home)
    params = StdioServerParameters(**launch, cwd=directory)

    started = False

    async def handshake(stderr) -> bool:
        nonlocal started
        async with asyncio.timeout(CHECK_TIMEOUT):
            async with stdio_client(params, errlog=stderr) as (read, write):
                started = True
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    observed = {
                        tool.name: tool.inputSchema for tool in listed.tools
                    }
                    if observed != expected_contract(install):
                        return ""
                    return _contract_digest(observed)

    with tempfile.TemporaryFile() as stderr:
        try:
            digest = asyncio.run(handshake(stderr))
            if digest:
                return digest
        except Exception as exc:
            detail = read_process_stderr(stderr)
            if _has_error(exc, TimeoutError):
                code = "mcp_timeout"
            elif detail == "ModuleNotFoundError: No module named 'mcp'":
                code = "mcp_missing"
            elif not started and _has_error(exc, OSError):
                code = "mcp_start_failed"
            else:
                code = "mcp_handshake_failed"
            kind = type(exc).__name__
            logger.warning("MCP verification %s (%s), stderr=%s", code, kind, detail or kind)
            raise BridgeCheckError(code) from exc
        logger.warning(
            "MCP bridge did not list the required memory tools, stderr=%s",
            read_process_stderr(stderr) or "no safe error details",
        )
        raise BridgeCheckError("mcp_handshake_failed")
