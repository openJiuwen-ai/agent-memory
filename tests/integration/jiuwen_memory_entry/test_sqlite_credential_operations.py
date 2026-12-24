# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verification against the real HTTP server and an independent operator process."""

import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from contextlib import closing, contextmanager
from http.client import HTTPConnection
from pathlib import Path
from threading import Timer
from typing import NamedTuple

import pytest

from jiuwen_memory.api._credential_maintenance import _ports
from jiuwen_memory.common.security.audit_integrity.base import AuditIntegrityStatus

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.name != "posix", reason="POSIX volume"),
]
_ROOT = Path(__file__).resolve().parents[3]
_TOKEN = "throwaway-integration-root"
_CLI = [sys.executable, "-m", "jiuwen_memory.api._credential_maintenance"]
_SUBJECT = ["--org", "ops", "--user", "u"]
_SCOPE = {"org": "ops", "user": "u"}

# The worker calls the production CLI on every request, without reimporting the package 300 times.
_OPERATOR = """
import io, json, sys, time
from contextlib import redirect_stdout, redirect_stderr
from jiuwen_memory.api._credential_maintenance import main

commands = sys.stdin
for line in commands:
    args, root = json.loads(line)
    out, err = io.StringIO(), io.StringIO()
    sys.stdin = io.StringIO(root + "\\n")
    start = time.monotonic()
    print("started", flush=True)
    with redirect_stdout(out), redirect_stderr(err):
        code = main(args)
    print(json.dumps([code, out.getvalue(), err.getvalue(), time.monotonic() - start]), flush=True)
"""


def config(tmp_path, *, chain, retry_budget=8):
    security = {"authenticator": "issuer"}
    memory = {
        "security": {"default": {"target": "standard", "params": security}},
        "authenticator": {"issuer": {"target": "api_key", "params": {
            "key_store": "principal", "root_api_key": _TOKEN,
        }}},
        "key_store": {"principal": {"target": "sqlite", "params": {
            "path": str(tmp_path / "keys.db"),
        }}},
        "audit": {"default": {"target": "sqlite", "params": {
            "db_path": str(tmp_path / "audit.db"),
        }}},
        "rate_limiter": {"ingress": {"target": "token_bucket", "params": {
            "capacity": 20000, "refill_per_sec": 20000,
        }}},
        "kv_store": {"default": {"target": "sqlite", "params": {
            "db_path": str(tmp_path / "memory.db"),
        }}},
    }
    security["rate_limiter"] = "ingress"
    if chain:
        security.update(audit_integrity="default", cryptography="default")
        memory["key_provider"] = {
            "audit": {"target": "local", "params": {"key_hex": "44" * 32}},
            "envelope": {"target": "local", "params": {"key_hex": "55" * 32}},
        }
        memory["cryptography"] = {
            "default": {"target": "local", "params": {"key_provider": "envelope"}},
        }
        memory["audit_integrity"] = {
            "default": {"target": "chained_hmac", "params": {
                "key_provider": "audit", "audit": "default", "max_cas_retries": retry_budget,
            }},
        }
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"memory_api": memory}))
    return path, memory


@contextmanager
def server(path):
    with (path.parent / "server.log").open("w+") as log, subprocess.Popen(
        [sys.executable, "-m", "jiuwen_memory_entry.http_server", "--port", "0", str(path)],
        cwd=_ROOT, stdout=log, stderr=log,
    ) as proc:
        try:
            cutoff = time.monotonic() + 25
            while time.monotonic() < cutoff:
                log.seek(0)
                lines = log.readlines()
                started = next(
                    (line for line in reversed(lines) if "on http://127.0.0.1:" in line), "",
                )
                if started and proc.poll() is None:
                    port = int(started.rpartition(":")[2])
                    if call(port, "GET", "/healthz")[0] == 200:
                        break
                assert proc.poll() is None, "".join(lines)
                time.sleep(0.05)
            else:
                pytest.fail("HTTP server did not start")
            yield port
        finally:
            if proc.poll() is None:
                proc.terminate()
                returncode = proc.wait(timeout=38)
                assert returncode == 0


def call(port, method="POST", path="/v1/list", key=_TOKEN, payload=None):
    with closing(HTTPConnection("127.0.0.1", port, timeout=20)) as http:
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
        data = json.dumps(payload or {"scope": _SCOPE}) if method == "POST" else None
        http.request(method, path, data, headers)
        response = http.getresponse()
        return response.status, response.getheader("X-Request-ID"), json.loads(response.read())


def cli(path, *args, key=_TOKEN):
    return subprocess.run(
        [*_CLI, "--config", str(path), *args], cwd=_ROOT,
        input=key + "\n", capture_output=True, text=True, timeout=25,
    )


class MaintenanceResult(NamedTuple):
    """Captured output and elapsed time of one maintenance command."""

    returncode: int
    stdout: str
    stderr: str
    elapsed: float


def _stop_operator(operator):
    operator.stdin.close()
    try:
        returncode = operator.wait(timeout=10)
        assert returncode == 0
    except subprocess.TimeoutExpired:
        operator.kill()
        raise


@contextmanager
def operator_session(path):
    """Reuse imports, never an open credential store, lease or audit logger."""
    with subprocess.Popen(
        [sys.executable, "-c", _OPERATOR], cwd=_ROOT, stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, text=True,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    ) as operator:
        def invoke(*args, key=_TOKEN, during=None, config_path=path):
            # Bound both the startup handshake and a stalled maintenance command.
            timer = Timer(25, operator.kill)
            timer.start()
            try:
                command = ["--config", str(config_path), *args]
                operator.stdin.write(json.dumps([command, key]) + "\n")
                operator.stdin.flush()
                signal = operator.stdout.readline().strip()
                assert signal == "started"
                if during is not None:
                    during()
                return MaintenanceResult(*json.loads(operator.stdout.readline()))
            finally:
                timer.cancel()

        try:
            yield invoke
        finally:
            _stop_operator(operator)


def _events(db):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(
            "SELECT seq, action, target_id, detail_json FROM audit_events ORDER BY seq"
        ).fetchall()


def _verify(memory, db):
    with _ports(memory) as (_, _, _, integrity, _, _):
        assert integrity.verify().status is AuditIntegrityStatus.CLEAN
    seq = [row[0] for row in _events(db)]
    assert seq == list(range(1, len(seq) + 1))


@pytest.mark.parametrize("chain", [False, True], ids=["ordinary", "chained_hmac"])
def test_live_credential_rounds(tmp_path, chain):
    path, memory = config(tmp_path, chain=chain)
    db = tmp_path / "audit.db"
    samples = []
    expected_http = Counter()
    keys = []
    rounds = int(os.environ.get("AM_CREDENTIAL_TEST_ROUNDS", "3"))
    assert rounds > 0
    # Use a separate empty store so the server and operator can import in parallel.
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    missing_config, _ = config(empty, chain=chain)
    with operator_session(path) as invoke, server(path) as port:
        missing = invoke("list", *_SUBJECT, config_path=missing_config)
        assert missing.returncode == 1
        assert not (empty / "audit.db").exists() and not (empty / "keys.db").exists()

        def exercise_http():
            # The operator runs in parallel after "started". Keep the same minimum load
            # without growing the audit chain in proportion to the machine's latency.
            for _ in range(2):
                status, request_id, _ = call(port)
                assert status == 200
                expected_http[request_id, "authenticate"] += 1
                expected_http[request_id, "list"] += 1

        def concurrent_operation(*args):
            result = invoke(*args, during=exercise_http)
            assert result.returncode == 0, result.stderr
            samples.append(result.elapsed)
            return json.loads(result.stdout)

        for _ in range(rounds):
            issued = concurrent_operation(
                "issue", *_SUBJECT, "--role", "user",
            )
            keys.append(issued["key_fp"])
            status, req, _ = call(port, key=issued["key"])
            assert status == 200
            expected_http[req, "authenticate"] += 1
            expected_http[req, "list"] += 1
            listing = concurrent_operation("list", *_SUBJECT)["keys"]
            active = [item for item in listing if not item["revoked"]]
            assert len(active) == 1 and active[0]["actor"]["user"] == "u"
            assert active[0]["key_fp"] == issued["key_fp"]
            assert concurrent_operation("revoke", active[0]["key_fp"])["revoked"]
            status, req, _ = call(port, key=issued["key"])
            assert status == 401
            expected_http[req, "authenticate"] += 1
        # A mutation through the serving runtime proves that it did not latch degraded.
        status, req, _ = call(port, path="/v1/add", payload={
            "scope": _SCOPE, "content": "sqlite credential verification",
        })
        assert status == 200
        expected_http[req, "authenticate"] += 1
        expected_http[req, "add"] += 1
    events = [(action, target, json.loads(detail)) for _, action, target, detail in _events(db)]
    counts = Counter((action, detail.get("phase")) for action, _, detail in events)
    for action in ("issue_key", "list_keys", "revoke_key"):
        assert counts[action, "authorization"] == counts[action, "outcome"] == rounds
    issued_targets = []
    for action, target, detail in events:
        if action == "issue_key" and detail.get("phase") == "outcome":
            issued_targets.append(target)
    assert Counter(issued_targets) == Counter(keys)
    actual_http = Counter()
    operations = {}
    for action, _, detail in events:
        request_id = detail["request_id"]
        if action in {"issue_key", "list_keys", "revoke_key"}:
            operations.setdefault((request_id, action), []).append(detail["phase"])
            if detail["phase"] == "outcome":
                assert detail["status"] == "completed"
        else:
            actual_http[request_id, action] += 1
    assert actual_http == expected_http
    assert len(operations) == 3 * rounds
    assert all(phases == ["authorization", "outcome"] for phases in operations.values())
    requests = sum(n for (_, action), n in actual_http.items() if action == "authenticate")
    if chain:
        _verify(memory, db)
    assert db.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "keys.db").stat().st_mode & 0o777 == 0o600
    logging.getLogger(__name__).info(
        "%d rounds, %d HTTP requests, %d events, maintenance max %.3fs",
        rounds, requests, len(events), max(samples),
    )


@pytest.mark.parametrize("chain", [False, True])
def test_fail_closed_and_reconcile_committed_operation(tmp_path, chain):
    path, memory = config(tmp_path, chain=chain)
    db = tmp_path / "audit.db"
    with operator_session(path) as invoke, server(path) as port:
        denied = invoke("issue", *_SUBJECT, "--role", "root")
        assert denied.returncode == 1 and not denied.stdout
        denied = invoke("list", *_SUBJECT, key="wrong")
        assert denied.returncode == 1 and not denied.stdout
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("""CREATE TRIGGER inject BEFORE INSERT ON audit_events
                WHEN new.action = 'issue_key'
                  AND json_extract(new.detail_json, '$.phase') = 'outcome'
                BEGIN SELECT RAISE(ABORT, 'test-only audit failure'); END""")
        issued = invoke("issue", *_SUBJECT, "--role", "user")
        assert issued.returncode == 1 and not issued.stdout
        issue_state = json.loads(issued.stderr)
        assert issue_state == {
            "status": "committed_audit_outcome_failed_needs_revoke",
            "key_fp": issue_state["key_fp"],
        }
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DROP TRIGGER inject")
            conn.execute("""CREATE TRIGGER inject BEFORE INSERT ON audit_events
                WHEN new.action = 'revoke_key'
                  AND json_extract(new.detail_json, '$.phase') = 'outcome'
                BEGIN SELECT RAISE(ABORT, 'test-only audit failure'); END""")
        listing = json.loads(invoke("list", *_SUBJECT).stdout)["keys"]
        assert len(listing) == 1 and listing[0]["key_fp"] == issue_state["key_fp"]
        revoked = invoke("revoke", listing[0]["key_fp"])
        assert revoked.returncode == 1 and not revoked.stdout
        assert json.loads(revoked.stderr)["status"] == "revoked_audit_outcome_failed"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DROP TRIGGER inject")
        # A fresh process must also be able to reconcile the committed revocation.
        retry = cli(path, "revoke", listing[0]["key_fp"])
        assert retry.returncode == 0 and json.loads(retry.stdout)["revoked"]
        assert call(port, path="/v1/add", payload={
            "scope": _SCOPE, "content": "the live process still accepts writes",
        })[0] == 200
    if chain:
        _verify(memory, db)


@pytest.mark.parametrize("chain", [False, True])
def test_other_writer_lock_timeout_is_process_local(tmp_path, chain):
    path, memory = config(tmp_path, chain=chain, retry_budget=1)
    db = tmp_path / "audit.db"
    with operator_session(path) as invoke, server(path) as port:
        with closing(sqlite3.connect(db)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            outcome = invoke("issue", *_SUBJECT, "--role", "user")
            assert outcome.elapsed >= 4.8
            assert outcome.returncode == 1 and not outcome.stdout
            assert json.loads(outcome.stderr)["status"] == "authorization_audit_failed"
            writer.rollback()
        assert json.loads(invoke("list", *_SUBJECT).stdout)["keys"] == []
        status, _, body = call(port, path="/v1/add", payload={
            "scope": _SCOPE, "content": "the service process was not degraded",
        })
        assert status == 200, body
    if chain:
        _verify(memory, db)


def test_service_protected_audit_failure_latches_only_service(tmp_path):
    path, memory = config(tmp_path, chain=True)
    db = tmp_path / "audit.db"
    with server(path) as port:
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("""CREATE TRIGGER inject BEFORE INSERT ON audit_events
                WHEN new.action = 'authenticate'
                BEGIN SELECT RAISE(ABORT, 'test-only audit failure'); END""")
        status, _, body = call(port)
        assert status == 400 and body["error"] == "AuditIntegrityError", body
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("DROP TRIGGER inject")
        status, _, body = call(port, path="/v1/add", payload={
            "scope": _SCOPE, "content": "mutation must be isolated",
        })
        assert status == 400 and body["error"] == "AuditIntegrityError", body
        assert "degraded" in body["message"]
        assert json.loads(cli(path, "list", *_SUBJECT).stdout)["keys"] == []
    _verify(memory, db)


def test_rejects_corrupt_chain_missing_key_and_wrong_audit_mode(tmp_path):
    path, memory = config(tmp_path, chain=True)
    with operator_session(path) as invoke:
        with server(path):
            issued = invoke("issue", *_SUBJECT, "--role", "user")
            assert issued.returncode == 0, issued.stderr
        _check_rejected_operations(tmp_path, memory, invoke, json.loads(issued.stdout)["key_fp"])
    with closing(sqlite3.connect(tmp_path / "keys.db")) as conn:
        assert conn.execute("SELECT revoked FROM principal_keys").fetchall() == [(0,)]


def _check_rejected_operations(tmp_path, memory, invoke, key_fp):
    alternate = tmp_path / "alternate.json"
    saved = memory["key_provider"]["audit"]["params"]
    memory["key_provider"]["audit"]["params"] = {
        "key_file": str(tmp_path / "missing"), "create_key_file": True,
    }
    alternate.write_text(json.dumps({"memory_api": memory}))
    blocked = invoke("revoke", key_fp, config_path=alternate)
    assert blocked.returncode == 1 and not blocked.stdout and not (tmp_path / "missing").exists()
    memory["key_provider"]["audit"]["params"] = saved
    del memory["security"]["default"]["params"]["audit_integrity"]
    del memory["audit_integrity"]
    alternate.write_text(json.dumps({"memory_api": memory}))
    blocked = invoke("list", *_SUBJECT, config_path=alternate)
    assert blocked.returncode == 1 and not blocked.stdout
    with closing(sqlite3.connect(tmp_path / "audit.db")) as conn, conn:
        conn.execute("UPDATE audit_events SET detail_json = '{}' WHERE seq = 1")
    blocked = invoke("revoke", key_fp)
    assert blocked.returncode == 1 and not blocked.stdout
    assert json.loads(blocked.stderr)["status"] == "audit_integrity_failed"


def test_scoped_enumeration_lease_restart_and_wal_permissions(tmp_path):
    from jiuwen_memory.common.security._private_sqlite import credential_lease

    path, _ = config(tmp_path, chain=False)
    db = tmp_path / "audit.db"
    with operator_session(path) as invoke:
        with server(path) as port:
            first = json.loads(invoke("issue", *_SUBJECT, "--role", "user").stdout)
            scoped = invoke("issue", *_SUBJECT, "--role", "user", "--space", "s", "--session", "t")
            assert scoped.returncode == 0, scoped.stderr
            candidates = json.loads(invoke("list", *_SUBJECT).stdout)["keys"]
            assert {item["actor"]["space"] for item in candidates} == {"", "s"}
            assert {item["actor"]["session"] for item in candidates} == {"", "t"}
            assert all("key" not in item and "key_hash" not in item for item in candidates)
            with credential_lease(str(tmp_path / "keys.db"), initialize=False):
                blocked = invoke("list", *_SUBJECT)
                assert blocked.returncode == 1 and not blocked.stdout
            assert invoke("revoke", first["key_fp"]).returncode == 0
            assert call(port, key=first["key"])[0] == 401

        # One cold restart verifies both durable revocation and permission repair.
        db.chmod(0o644)
        with server(path) as port:
            assert db.stat().st_mode & 0o777 == 0o600
            assert call(port, key=first["key"])[0] == 401
        _assert_wal_permissions(db, invoke)


def _assert_wal_permissions(db, invoke):
    with closing(sqlite3.connect(db)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("SELECT count(*) FROM audit_events").fetchall()
        for suffix in ("-wal", "-shm"):
            suffix_path = Path(str(db) + suffix)
            assert suffix_path.stat().st_mode & 0o777 == 0o600
            assert suffix_path.stat().st_uid == os.geteuid()
        assert invoke("list", *_SUBJECT).returncode == 0
        wal = Path(str(db) + "-wal")
        wal.chmod(0o644)
        try:
            blocked = invoke("list", *_SUBJECT)
            assert blocked.returncode == 1 and not blocked.stdout
        finally:
            wal.chmod(0o600)


def test_encrypted_volume_configuration_and_delegation_ceiling(tmp_path):
    from jiuwen_memory.common.security.authentication.key_store import fingerprint

    path, memory = config(tmp_path, chain=True)
    memory["globals"] = {
        "storage_encryption_enabled": True,
        "storage_encryption_cryptography": "default",
    }
    for namespace, name, field in (
        ("audit", "default", "db_path"), ("key_store", "principal", "path"),
        ("kv_store", "default", "db_path"),
    ):
        params = memory[namespace][name]["params"]
        params["at_rest"] = {
            "method": "volume", "reference": "private-test-volume",
            "bindings": {field: params[field]},
        }
    key_file = tmp_path / "volume.key"
    key_file.write_text("55" * 32)
    key_file.chmod(0o600)
    memory["key_provider"]["envelope"]["params"] = {
        "key_file": str(key_file), "key_env": "", "create_key_file": False,
    }
    del memory["security"]["default"]["params"]["cryptography"]
    path.write_text(json.dumps({"memory_api": memory}))
    with operator_session(path) as invoke, server(path):
        issued = invoke("issue", *_SUBJECT, "--role", "user")
        assert issued.returncode == 0, issued.stderr
        denied = invoke("list", *_SUBJECT, key=json.loads(issued.stdout)["key"])
        assert denied.returncode == 1 and json.loads(denied.stderr)["status"] == "permission_denied"
        key_file.rename(tmp_path / "volume.key.held")
        blocked = invoke("revoke", json.loads(issued.stdout)["key_fp"])
        assert blocked.returncode == 1 and not blocked.stdout
        (tmp_path / "volume.key.held").rename(key_file)
        alternate = tmp_path / "delegation.json"
        memory["security"]["default"]["params"]["delegation_bindings"] = {
            fingerprint(_TOKEN): "bound-root",
        }
        alternate.write_text(json.dumps({"memory_api": memory}))
        denied = invoke("revoke", json.loads(issued.stdout)["key_fp"], config_path=alternate)
        assert denied.returncode == 1 and json.loads(denied.stderr)["status"] == "permission_denied"
        assert not json.loads(invoke("list", *_SUBJECT).stdout)["keys"][0]["revoked"]
        assert key_file.stat().st_mode & 0o777 == 0o600
    _verify(memory, tmp_path / "audit.db")


@pytest.mark.parametrize("chain", [False, True])
def test_credential_failure_outcomes(tmp_path, chain):
    path, memory = config(tmp_path, chain=chain)
    db = tmp_path / "audit.db"
    with operator_session(path) as invoke, server(path):
        issued = invoke("issue", *_SUBJECT, "--role", "user")
        assert issued.returncode == 0
        for extra in [("--role", "admin"), ("--role", "user", "--space", " ")]:
            failed = invoke("issue", *_SUBJECT, *extra)
            assert failed.returncode == 1 and not failed.stdout
            assert json.loads(failed.stderr)["status"] == "invalid_credential_operation"
        with closing(sqlite3.connect(tmp_path / "keys.db")) as conn:
            conn.execute("""CREATE TRIGGER fail_revoke BEFORE UPDATE ON principal_keys
                BEGIN SELECT RAISE(ABORT, 'test-only storage failure'); END""")
        failed = invoke("revoke", json.loads(issued.stdout)["key_fp"])
        assert failed.returncode == 1 and not failed.stdout
        assert json.loads(failed.stderr)["status"] == "commit_status_unknown"
    events = [json.loads(detail) for _, _, _, detail in _events(db)]
    assert len(events) == 8
    for index, status in enumerate([
        "completed", "invalid_credential_operation", "invalid_credential_operation",
        "commit_status_unknown",
    ]):
        start, end = events[2 * index:2 * index + 2]
        assert start["request_id"] == end["request_id"]
        assert (start["phase"], end["phase"]) == ("authorization", "outcome")
        assert end["status"] == status
        if index < 3:
            assert start["target_role"] == end["target_role"] == ("admin" if index == 1 else "user")
    if chain:
        _verify(memory, db)


def test_storage_and_outcome_failure_preserve_reconciliation_status(tmp_path):
    path, _ = config(tmp_path, chain=False)
    with server(path):
        with closing(sqlite3.connect(tmp_path / "keys.db")) as conn:
            conn.execute("""CREATE TRIGGER fail_issue BEFORE INSERT ON principal_keys
                BEGIN SELECT RAISE(ABORT, 'test-only storage failure'); END""")
        with closing(sqlite3.connect(tmp_path / "audit.db")) as conn:
            conn.execute("""CREATE TRIGGER fail_outcome BEFORE INSERT ON audit_events
                WHEN json_extract(new.detail_json, '$.phase') = 'outcome'
                BEGIN SELECT RAISE(ABORT, 'test-only audit failure'); END""")
        result = cli(path, "issue", *_SUBJECT, "--role", "user")
        assert result.returncode == 1 and not result.stdout
        report = json.loads(result.stderr)
        assert len(report["key_fp"]) == 64
        assert report == {
            "status": "commit_status_unknown", "key_fp": report["key_fp"],
            "outcome_audit_failed": True,
        }


def test_credential_backend_failure_is_retryable(tmp_path):
    path, _ = config(tmp_path, chain=False)
    with server(path) as port, closing(sqlite3.connect(tmp_path / "keys.db")) as conn:
        conn.execute("ALTER TABLE principal_keys RENAME COLUMN key_hash TO damaged")
        status, _, body = call(port, key="invalid")
        assert status == 503 and body["retryable"] is True
        assert "key_hash" not in str(body)


@pytest.mark.parametrize("args, status", [
    (["list", "--org", "ops", "--user", ""], "invalid_credential_operation"),
    (["revoke", "not-a-fingerprint"], "invalid_key_fingerprint"),
])
def test_authorization_precedes_invalid_input(tmp_path, args, status):
    path, _ = config(tmp_path, chain=False)
    with operator_session(path) as invoke, server(path):
        denied = invoke(*args, key="wrong")
        assert not denied.stdout and json.loads(denied.stderr)["status"] == "permission_denied"
        invalid = invoke(*args)
        assert not invalid.stdout and json.loads(invalid.stderr)["status"] == status
    rows = _events(tmp_path / "audit.db")
    assert "not-a-fingerprint" not in str(rows)
    details = [json.loads(row[3]) for row in rows]
    assert [item["phase"] for item in details] == ["authorization", "authorization", "outcome"]
    assert details[1]["request_id"] == details[2]["request_id"]
    assert details[2]["status"] == status


def test_server_owns_credential_connection_and_checks_roles(tmp_path):
    from jiuwen_memory.api import BackendError, assemble_server_runtime

    _, memory = config(tmp_path, chain=False)
    runtime = assemble_server_runtime(config=memory)
    try:
        auth = runtime.security_runtime.authenticator
        auth.health()
        with closing(sqlite3.connect(tmp_path / "keys.db")) as conn:
            conn.execute("DROP TABLE principal_roles")
        with pytest.raises(BackendError):
            auth.health()
    finally:
        runtime.close()
    runtime.close()
    with pytest.raises(BackendError) as failure:
        auth.key_store.health()
    assert isinstance(failure.value.__cause__, sqlite3.ProgrammingError)
