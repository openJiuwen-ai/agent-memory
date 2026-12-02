# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Restart the real HTTP entry process against the same MariaDB governance database."""

from __future__ import annotations

import http.client
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from jiuwen_memory.common.security.authentication.key_store import KeyStoreProducer, fingerprint
from jiuwen_memory.common.security.authorization.store import DelegationStoreProducer
from jiuwen_memory.common.security.bootstrap import register_security
from jiuwen_memory.common.security.types import Action, Delegation, Role
from jiuwen_memory.common.type_def.scope import Scope
from jiuwen_memory.config.context import AssemblyContext

pytestmark = pytest.mark.integration
_REPO = Path(__file__).resolve().parents[3]


def _call(port, key, method, data, *, expected=200):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        connection.request(
            "POST",
            f"/v1/{method}",
            body=json.dumps(data),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
        )
        response = connection.getresponse()
        body = json.load(response)
        assert response.status == expected, (method, response.status, body)
        return body
    finally:
        connection.close()


@contextmanager
def _server(config, environment):
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    with (config.parent / "server.log").open("a+") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "jiuwen_memory_entry.http_server",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                str(config),
            ],
            env=environment,
            cwd=config.parent,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and process.poll() is None:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                try:
                    connection.request("GET", "/healthz")
                    if connection.getresponse().status == 200:
                        break
                except OSError:
                    pass
                finally:
                    connection.close()
                time.sleep(0.05)
            else:
                log.seek(0)
                pytest.fail("HTTP service did not start: " + log.read()[-1800:])
            yield port
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def _config(tmp_path, agent_fingerprint, delegation_id):
    profile = yaml.safe_load((_REPO / "deploy/docker/mariadb/governance.yml").read_text())
    settings = profile["memory_api"]
    audit = yaml.safe_load((_REPO / "examples/security/audit.yml").read_text())["memory_api"]
    for namespace in ("key_provider", "audit_integrity", "workload_guard"):
        settings[namespace] = audit[namespace]
    settings["security"]["default"]["params"].update(
        audit_integrity="default",
        audit_verify_guard="audit_verify",
        delegation_bindings={agent_fingerprint: delegation_id},
    )
    # Only business memory needs a persistent local fixture on upstream mem2.0.
    settings["kv_store"] = {
        "default": {
            "target": "sqlite",
            "params": {"db_path": str(tmp_path / "business.db"), "fixed_path": True},
        }
    }
    config = tmp_path / "service.yml"
    config.write_text(yaml.safe_dump(profile))
    return config


def test_http_governance_across_process_rebuild(mariadb_governance_dsn, tmp_path):
    register_security()
    params = {"dsn": mariadb_governance_dsn}
    keys = KeyStoreProducer.build("mariadb", params, AssemblyContext())
    delegations = DelegationStoreProducer.build("mariadb", params, AssemblyContext())
    alice = {"org": "dbs-test", "user": "alice"}
    bob = {"org": "dbs-test", "user": "bob"}
    agent = Scope(org="dbs-test", agent="assistant", session="session-1")
    alice_key = keys.issue(Scope(**alice), Role.USER)
    bob_key = keys.issue(Scope(**bob), Role.USER)
    agent_key = keys.issue(agent, Role.USER)
    agent_fingerprint = fingerprint(agent_key)
    delegation_id = "agent-on-behalf-of-alice"
    delegations.add(
        Delegation(
            delegation_id=delegation_id,
            delegator=Scope(**alice),
            delegate=agent,
            actions=frozenset({Action.READ, Action.WRITE}),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            bound_credential_id=agent_fingerprint,
            bound_session=agent.session,
        )
    )
    root_key = secrets.token_urlsafe(32)
    config = _config(tmp_path, agent_fingerprint, delegation_id)
    environment = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(map(str, [_REPO, _REPO / "jiuwen_memory_entry/core"])),
        MARIADB_GOVERNANCE_DSN=mariadb_governance_dsn,
        AGENT_MEMORY_ROOT_API_KEY=root_key,
        MARIADB_GOVERNANCE_AT_REST_REFERENCE="disposable-test-db",
        AGENT_MEMORY_AUDIT_ROOT_KEY=secrets.token_hex(32),
    )

    with _server(config, environment) as port:
        reads = []
        for owner, own_key, other_key in ((alice, alice_key, bob_key), (bob, bob_key, alice_key)):
            write = {"scope": owner, "content": "private memory for " + owner["user"]}
            (unit,) = _call(port, own_key, "add", write)
            read = {"scope": owner, "unit_id": unit["id"]}
            assert _call(port, own_key, "get", read)["segments"][0]["content"] == write["content"]
            _call(port, other_key, "get", read, expected=403)
            _call(port, other_key, "add", write, expected=403)
            reads.append(read)
        alice_read, bob_read = reads
        alice_grant = _call(
            port,
            alice_key,
            "grant",
            {
                "grant": {
                    "grantor": alice,
                    "grantee": bob,
                    "actions": ["read"],
                }
            },
        )
        assert alice_grant["grant_id"]
        assert _call(port, bob_key, "get", alice_read)["id"] == alice_read["unit_id"]
        _call(port, bob_key, "add", {"scope": alice, "content": "forbidden"}, expected=403)
        (delegated,) = _call(port, agent_key, "add", {"scope": alice, "content": "delegated write"})
        assert delegated["system_metadata"]["author_principal"] == "user:alice"
        assert delegated["system_metadata"]["author_agent"] == "assistant"
        _call(port, agent_key, "get", bob_read, expected=403)
        audit_before = _call(port, root_key, "verify_audit", {})
        assert audit_before["status"] == "clean" and audit_before["checked_count"] > 0

    with _server(config, environment) as port:
        assert _call(port, alice_key, "get", alice_read)["id"] == alice_read["unit_id"]
        assert _call(port, bob_key, "get", alice_read)["id"] == alice_read["unit_id"]
        assert _call(port, agent_key, "get", alice_read)["id"] == alice_read["unit_id"]
        _call(port, alice_key, "revoke", {"grant": alice_grant})
        _call(port, bob_key, "get", alice_read, expected=403)
        delegations.revoke(delegation_id)
        _call(port, agent_key, "get", alice_read, expected=401)
        active_bob_key = keys.issue(Scope(**bob), Role.USER)
        keys.revoke(fingerprint(bob_key))
        _call(port, bob_key, "get", bob_read, expected=401)

    with _server(config, environment) as port:
        _call(port, agent_key, "get", alice_read, expected=401)
        _call(port, bob_key, "get", bob_read, expected=401)
        assert _call(port, alice_key, "get", alice_read)["id"] == alice_read["unit_id"]
        assert _call(port, active_bob_key, "get", bob_read)["id"] == bob_read["unit_id"]
        _call(port, active_bob_key, "get", alice_read, expected=403)
        events = _call(port, root_key, "audit", {"filters": {}})
        assert {"grant", "revoke", "add", "get"} <= {event["action"] for event in events}
        assert any(event["decision"] == "deny" and event["action"] == "get" for event in events)
        audit_after = _call(port, root_key, "verify_audit", {})
        assert audit_after["status"] == "clean"
        assert audit_after["checked_count"] > audit_before["checked_count"]
